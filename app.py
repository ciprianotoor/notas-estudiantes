import io
import csv
import json
import os
import shutil
import sqlite3
import uuid
import random
import math
from datetime import datetime, timedelta
from functools import wraps
from flask import Flask, flash, make_response, redirect, render_template, request, send_file, session, url_for
from openpyxl import Workbook, load_workbook
from reportlab.lib.pagesizes import A4, landscape, letter, legal
from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.lib.units import cm, inch
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image as PDFImage, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from xml.sax.saxutils import escape
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "cambia-esta-clave-en-produccion")
# Use workspace-local data directory by default to avoid permission issues on /data
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "data", "notas.db"))
UPLOAD_DIR = os.environ.get("UPLOAD_DIR", os.path.join(BASE_DIR, "data", "uploads"))
PARTIALS = range(1, 5)
GRADE_OPTIONS = ("Educación inicial", "1ro", "2do", "3ro", "4to", "5to", "6to", "7mo", "8vo", "9no", "10mo", "11mo", "12mo")
SECTION_OPTIONS = ("A", "B", "C", "D", "E", "F", "Libre")
SHIFT_OPTIONS = ("Matutino", "Vespertino", "Despertino", "Nocturno", "Sabatino", "Dominical")


def draw_standard_pdf_header(canvas, doc, school_name, academic_year=None):
    """Draw a consistent footer without overlapping report content."""
    canvas.saveState()
    width, height = doc.pagesize
    bottom = 7
    canvas.setStrokeColor(colors.HexColor("#c4ced9"))
    canvas.setLineWidth(.4)
    canvas.line(doc.leftMargin, bottom + 8, width - doc.rightMargin, bottom + 8)
    canvas.setFillColor(colors.HexColor("#26384a"))
    canvas.setFont("Helvetica", 8)
    canvas.drawString(doc.leftMargin, bottom, f"Página {doc.page}")
    canvas.setFont("Helvetica-Bold", 8)
    canvas.drawCentredString(width / 2, bottom, str(school_name or "Centro educativo"))
    canvas.setFont("Helvetica", 8)
    canvas.drawRightString(width - doc.rightMargin, bottom, f"Año lectivo: {academic_year or datetime.now().year}")
    canvas.restoreState()
LEVEL_OPTIONS = ("Inicial", "Primaria", "Secundaria", "Básica", "Multigrado", "Bachillerato")
TEACHER_LEVEL_OPTIONS = ("Educación inicial", "Primaria", "Secundaria")

# Arial no suele venir instalado en Linux; Liberation Sans es su sustituto
# compatible y conserva métricas y apariencia muy cercanas para el PDF.
try:
    pdfmetrics.registerFont(TTFont("Arial", "/usr/share/fonts/liberation/LiberationSans-Regular.ttf"))
    pdfmetrics.registerFont(TTFont("Arial-Bold", "/usr/share/fonts/liberation/LiberationSans-Bold.ttf"))
    PDF_FONT = "Arial"
    PDF_FONT_BOLD = "Arial-Bold"
except Exception:
    PDF_FONT = "Helvetica"
    PDF_FONT_BOLD = "Helvetica-Bold"


def clean_choice(value, allowed, default=""):
    text = (value or "").strip()
    if text in allowed:
        return text
    return default


def is_primary_grade(value):
    normalized = (value or "").strip().lower()
    return normalized in {"primaria", "educación primaria", "educacion primaria",
                          "1ro", "2do", "3ro", "4to", "5to", "6to"}


def db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def sync_approved_subjects():
    with db() as connection:
        administrator = connection.execute(
            "SELECT id FROM teachers WHERE is_admin=1 ORDER BY id LIMIT 1",
        ).fetchone()
        approved_subjects = connection.execute(
            "SELECT name FROM subject_catalog WHERE active=1 ORDER BY name",
        ).fetchall()
        for subject in approved_subjects:
            exists = connection.execute(
                "SELECT 1 FROM subjects WHERE name=? COLLATE NOCASE LIMIT 1",
                (subject["name"],),
            ).fetchone()
            if not exists:
                connection.execute(
                    "INSERT INTO subjects(name,created_by) VALUES(?,?)",
                    (subject["name"], administrator["id"] if administrator else None),
                )


def ensure_group_subject_classes(group_id):
    """Create the active catalog classes for a group and return their ids.

    Every student in the group starts with these subjects. The group guide is
    the default teacher; Admin/Director only maintain the catalog itself.
    """
    with db() as connection:
        group = connection.execute(
            "SELECT name,grade,section,academic_year,teacher_id FROM groups WHERE id=?",
            (group_id,),
        ).fetchone()
        if not group:
            return []
        subjects = connection.execute(
            "SELECT id,name FROM subjects ORDER BY name",
        ).fetchall()
        class_ids = []
        for subject in subjects:
            existing = connection.execute(
                """SELECT id FROM classes
                   WHERE group_id=? AND subject_id=? ORDER BY id LIMIT 1""",
                (group_id, subject["id"]),
            ).fetchone()
            if existing:
                class_ids.append(existing["id"])
                continue
            cursor = connection.execute(
                """INSERT INTO classes(name,subject_id,grade,year,section,group_id,teacher_id)
                   VALUES(?,?,?,?,?,?,?)""",
                (subject["name"], subject["id"], group["grade"] or group["name"],
                 group["academic_year"], group["section"] or "", group_id, group["teacher_id"]),
            )
            class_ids.append(cursor.lastrowid)
        active_students = connection.execute(
            "SELECT id FROM students WHERE group_id=? AND enrollment_status='active'",
            (group_id,),
        ).fetchall()
        for student in active_students:
            connection.executemany(
                "INSERT OR IGNORE INTO student_classes(student_id,class_id) VALUES(?,?)",
                [(student["id"], class_id) for class_id in class_ids],
            )
        return class_ids


def init_db():
    with db() as connection:
        connection.executescript("""
        CREATE TABLE IF NOT EXISTS settings (
            id INTEGER PRIMARY KEY CHECK(id=1), teacher_name TEXT NOT NULL DEFAULT 'Docente',
            group_name TEXT NOT NULL DEFAULT 'Grupo', teacher_password TEXT NOT NULL,
            evaluation_criteria TEXT NOT NULL DEFAULT '', school_name TEXT NOT NULL DEFAULT 'Colegio',
            logo_filename TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS students (
            id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL, subject TEXT DEFAULT '', section TEXT DEFAULT '',
            conduct TEXT DEFAULT '', observations TEXT DEFAULT '', group_id INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS grade_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, student_id INTEGER NOT NULL,
            partial INTEGER NOT NULL, action TEXT NOT NULL, details TEXT DEFAULT '',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(student_id) REFERENCES students(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS partial_grades (
            id INTEGER PRIMARY KEY AUTOINCREMENT, student_id INTEGER NOT NULL,
            partial INTEGER NOT NULL CHECK(partial BETWEEN 1 AND 4), work1 REAL DEFAULT 0,
            work2 REAL DEFAULT 0, work3 REAL DEFAULT 0, work4 REAL DEFAULT 0,
            work5 REAL DEFAULT 0, work6 REAL DEFAULT 0, exam REAL DEFAULT 0,
            exam_date TEXT DEFAULT '', recovery_type TEXT DEFAULT '', recovery_score REAL DEFAULT 0,
            recovery_date TEXT DEFAULT '', status TEXT DEFAULT 'En proceso',
            attendance REAL DEFAULT 0, comments TEXT DEFAULT '',
            UNIQUE(student_id, partial), FOREIGN KEY(student_id) REFERENCES students(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS conduct_evaluations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            partial INTEGER NOT NULL CHECK(partial BETWEEN 1 AND 4),
            quantitative REAL DEFAULT NULL,
            qualitative TEXT NOT NULL DEFAULT '',
            criteria TEXT DEFAULT '', incidents TEXT DEFAULT '', observations TEXT DEFAULT '',
            UNIQUE(student_id, partial), FOREIGN KEY(student_id) REFERENCES students(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS attendance_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            attendance_date TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'P' CHECK(status IN ('P','A','J','NJ')),
            observation TEXT DEFAULT '',
            recorded_by INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            -- Keep the initial definition compatible with installations that
            -- predate per-partial attendance; the migration below adds the
            -- `partial` column and rebuilds the legacy unique index.
            UNIQUE(student_id, attendance_date),
            FOREIGN KEY(group_id) REFERENCES groups(id) ON DELETE CASCADE,
            FOREIGN KEY(student_id) REFERENCES students(id) ON DELETE CASCADE
        );
        """)
        # Older resets did not remove conduct rows before resetting student IDs.
        # Discard those orphaned rows so a newly created student cannot inherit them.
        connection.execute("""
            DELETE FROM conduct_evaluations
            WHERE NOT EXISTS (
                SELECT 1 FROM students WHERE students.id=conduct_evaluations.student_id
            )
        """)
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(students)")}
        if "subject" not in columns:
            connection.execute("ALTER TABLE students ADD COLUMN subject TEXT DEFAULT ''")
        if "group_id" not in columns:
            connection.execute("ALTER TABLE students ADD COLUMN group_id INTEGER")
        for column, definition in (
            ("enrollment_status", "TEXT NOT NULL DEFAULT 'active'"),
            ("withdrawal_date", "TEXT DEFAULT ''"),
            ("withdrawal_note", "TEXT DEFAULT ''"),
            ("birth_date", "TEXT DEFAULT ''"),
            ("gender", "TEXT DEFAULT ''"),
            ("academic_situation", "TEXT NOT NULL DEFAULT 'Regular'"),
            ("guardian_name", "TEXT DEFAULT ''"),
            ("guardian_relationship", "TEXT DEFAULT ''"),
            ("guardian_phone", "TEXT DEFAULT ''"),
            ("guardian_alt_phone", "TEXT DEFAULT ''"),
            ("emergency_contact_name", "TEXT DEFAULT ''"),
            ("emergency_contact_relationship", "TEXT DEFAULT ''"),
            ("emergency_contact_phone", "TEXT DEFAULT ''"),
            ("address", "TEXT DEFAULT ''"),
            ("health_notes", "TEXT DEFAULT ''"),
            ("enrollment_date", "TEXT DEFAULT ''"),
            ("academic_year", "TEXT DEFAULT ''"),
            ("previous_school", "TEXT DEFAULT ''"),
            ("previous_grade", "TEXT DEFAULT ''"),
            ("birth_certificate_status", "TEXT DEFAULT 'Pendiente'"),
            ("identity_document_status", "TEXT DEFAULT 'Pendiente'"),
            ("certificate_status", "TEXT DEFAULT 'Pendiente'"),
            ("special_needs", "TEXT DEFAULT ''"),
            ("blood_type", "TEXT DEFAULT ''"),
            ("allergies", "TEXT DEFAULT ''"),
            ("authorized_medications", "TEXT DEFAULT ''"),
            ("authorized_pickup", "TEXT DEFAULT ''"),
            ("transport_route", "TEXT DEFAULT ''"),
            ("administrative_notes", "TEXT DEFAULT ''"),
        ):
            if column not in columns:
                connection.execute(f"ALTER TABLE students ADD COLUMN {column} {definition}")
        attendance_columns = {row["name"] for row in connection.execute("PRAGMA table_info(attendance_records)")}
        if "partial" not in attendance_columns:
            connection.execute("ALTER TABLE attendance_records ADD COLUMN partial INTEGER NOT NULL DEFAULT 1 CHECK(partial BETWEEN 1 AND 4)")
        attendance_indexes = connection.execute("PRAGMA index_list(attendance_records)").fetchall()
        for index in attendance_indexes:
            if index["unique"]:
                index_columns = [row["name"] for row in connection.execute(f"PRAGMA index_info({index['name']})").fetchall()]
                if index_columns == ["student_id", "attendance_date"]:
                    connection.execute("ALTER TABLE attendance_records RENAME TO attendance_records_old")
                    connection.execute("""CREATE TABLE attendance_records (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, group_id INTEGER NOT NULL,
                        student_id INTEGER NOT NULL, attendance_date TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'P' CHECK(status IN ('P','A','J','NJ')),
                        observation TEXT DEFAULT '', recorded_by INTEGER,
                        created_at TEXT DEFAULT CURRENT_TIMESTAMP, partial INTEGER NOT NULL DEFAULT 1 CHECK(partial BETWEEN 1 AND 4),
                        UNIQUE(student_id, attendance_date, partial),
                        FOREIGN KEY(group_id) REFERENCES groups(id) ON DELETE CASCADE,
                        FOREIGN KEY(student_id) REFERENCES students(id) ON DELETE CASCADE
                    )""")
                    connection.execute("""INSERT INTO attendance_records
                        (id,group_id,student_id,attendance_date,status,observation,recorded_by,created_at,partial)
                        SELECT id,group_id,student_id,attendance_date,status,observation,recorded_by,created_at,partial
                        FROM attendance_records_old""")
                    connection.execute("DROP TABLE attendance_records_old")
                    break
        grade_columns = {row["name"] for row in connection.execute("PRAGMA table_info(partial_grades)")}
        if "suggestions" not in grade_columns:
            connection.execute("ALTER TABLE partial_grades ADD COLUMN suggestions TEXT DEFAULT ''")
        for column in ("work5", "work6"):
            if column not in grade_columns:
                connection.execute(f"ALTER TABLE partial_grades ADD COLUMN {column} REAL DEFAULT 0")
        for column in ("work1_date", "work2_date", "work3_date", "work4_date", "work5_date", "work6_date"):
            if column not in grade_columns:
                connection.execute(f"ALTER TABLE partial_grades ADD COLUMN {column} TEXT DEFAULT ''")
        for column in ("exam_date", "recovery_type", "recovery_score", "recovery_date", "status", "attendance", "comments"):
            if column not in grade_columns:
                definition = "TEXT DEFAULT ''" if column in ("exam_date", "recovery_type", "recovery_date", "status", "comments") else "REAL DEFAULT 0"
                connection.execute(f"ALTER TABLE partial_grades ADD COLUMN {column} {definition}")
        connection.execute("UPDATE partial_grades SET recovery_score=40 WHERE recovery_score>40")
        setting_columns = {row["name"] for row in connection.execute("PRAGMA table_info(settings)")}
        if "evaluation_criteria" not in setting_columns:
            connection.execute("ALTER TABLE settings ADD COLUMN evaluation_criteria TEXT NOT NULL DEFAULT ''")
        if "school_name" not in setting_columns:
            connection.execute("ALTER TABLE settings ADD COLUMN school_name TEXT NOT NULL DEFAULT 'Colegio'")
        if "logo_filename" not in setting_columns:
            connection.execute("ALTER TABLE settings ADD COLUMN logo_filename TEXT NOT NULL DEFAULT ''")
        if not connection.execute("SELECT 1 FROM settings WHERE id=1").fetchone():
            connection.execute("INSERT INTO settings(id,teacher_name,group_name,teacher_password) VALUES(1,?,?,?)",
                               ("Docente", "Grupo", generate_password_hash("docente123")))
        default_group = connection.execute("SELECT id FROM groups ORDER BY id LIMIT 1").fetchone()
        if not default_group:
            # No crear grupos vacíos en una instalación limpia. Solo se conserva
            # el comportamiento legacy cuando ya existen estudiantes sin grupo.
            has_students = connection.execute("SELECT 1 FROM students LIMIT 1").fetchone()
            if has_students:
                group_name = connection.execute("SELECT group_name FROM settings WHERE id=1").fetchone()["group_name"]
                connection.execute("INSERT INTO groups(name) VALUES(?)", (group_name or "Grupo",))
                default_group = connection.execute("SELECT id FROM groups ORDER BY id LIMIT 1").fetchone()
        if default_group:
            connection.execute("UPDATE students SET group_id=? WHERE group_id IS NULL", (default_group["id"],))

        # Ensure teachers table and per-teacher settings
        connection.executescript("""
        CREATE TABLE IF NOT EXISTS teachers (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            email TEXT NOT NULL DEFAULT '', password TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP, is_admin INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS teacher_settings (
            id INTEGER PRIMARY KEY AUTOINCREMENT, teacher_id INTEGER NOT NULL UNIQUE,
            teacher_name TEXT NOT NULL DEFAULT 'Docente',
            group_name TEXT NOT NULL DEFAULT 'Grupo',
            evaluation_criteria TEXT NOT NULL DEFAULT '',
            school_name TEXT NOT NULL DEFAULT 'Colegio',
            logo_filename TEXT NOT NULL DEFAULT '',
            theme TEXT NOT NULL DEFAULT 'light',
            FOREIGN KEY(teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
        );
        """)
        teacher_columns = {row["name"] for row in connection.execute("PRAGMA table_info(teachers)")}
        if "is_admin" not in teacher_columns:
            connection.execute("ALTER TABLE teachers ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")
        for column, definition in (("grade", "TEXT DEFAULT ''"), ("section", "TEXT DEFAULT ''"), ("academic_year", "INTEGER DEFAULT NULL")):
            if column not in teacher_columns:
                connection.execute(f"ALTER TABLE teachers ADD COLUMN {column} {definition}")
        for column, definition in (("first_name", "TEXT DEFAULT ''"), ("last_name", "TEXT DEFAULT ''"), ("hire_date", "TEXT DEFAULT ''")):
            if column not in teacher_columns:
                connection.execute(f"ALTER TABLE teachers ADD COLUMN {column} {definition}")
        for column, definition in (("employment_status", "TEXT NOT NULL DEFAULT 'Activo'"), ("status_start_date", "TEXT DEFAULT ''"), ("status_end_date", "TEXT DEFAULT ''"), ("reentry_date", "TEXT DEFAULT ''")):
            if column not in teacher_columns:
                connection.execute(f"ALTER TABLE teachers ADD COLUMN {column} {definition}")
        for column, definition in (("account_type", "TEXT NOT NULL DEFAULT 'Docente'"), ("teaching_level", "TEXT DEFAULT ''")):
            if column not in teacher_columns:
                connection.execute(f"ALTER TABLE teachers ADD COLUMN {column} {definition}")
        teacher_setting_columns = {row["name"] for row in connection.execute("PRAGMA table_info(teacher_settings)")}
        if "theme" not in teacher_setting_columns:
            connection.execute("ALTER TABLE teacher_settings ADD COLUMN theme TEXT NOT NULL DEFAULT 'light'")
        if "conduct_labels" not in teacher_setting_columns:
            connection.execute("ALTER TABLE teacher_settings ADD COLUMN conduct_labels TEXT NOT NULL DEFAULT '{}'")
        # Add teacher_id columns if missing
        group_columns = {row["name"] for row in connection.execute("PRAGMA table_info(groups)")}
        if "teacher_id" not in group_columns:
            connection.execute("ALTER TABLE groups ADD COLUMN teacher_id INTEGER")
        for column, definition in (("grade", "TEXT DEFAULT ''"), ("section", "TEXT DEFAULT ''"), ("academic_year", "INTEGER DEFAULT NULL")):
            if column not in group_columns:
                connection.execute(f"ALTER TABLE groups ADD COLUMN {column} {definition}")
        for column, definition in (("whatsapp_link", "TEXT DEFAULT ''"), ("whatsapp_qr", "TEXT DEFAULT ''"), ("classroom_link", "TEXT DEFAULT ''"), ("classroom_qr", "TEXT DEFAULT ''"), ("teacher_contact_phone", "TEXT DEFAULT ''"), ("teacher_contact_email", "TEXT DEFAULT ''")):
            if column not in group_columns:
                connection.execute(f"ALTER TABLE groups ADD COLUMN {column} {definition}")
        student_columns = {row["name"] for row in connection.execute("PRAGMA table_info(students)")}
        if "teacher_id" not in student_columns:
            connection.execute("ALTER TABLE students ADD COLUMN teacher_id INTEGER")
        for column, definition in (("conduct_score", "REAL DEFAULT NULL"), ("conduct_criteria", "TEXT DEFAULT ''"), ("conduct_incidents", "TEXT DEFAULT ''")):
            if column not in student_columns:
                connection.execute(f"ALTER TABLE students ADD COLUMN {column} {definition}")
        for column, definition in (("inclusion_condition", "TEXT DEFAULT ''"), ("inclusion_needs", "TEXT DEFAULT ''"), ("inclusion_communication", "TEXT DEFAULT ''"), ("inclusion_sensory", "TEXT DEFAULT ''"), ("inclusion_strategies", "TEXT DEFAULT ''"), ("inclusion_adjustments", "TEXT DEFAULT ''"), ("inclusion_followup", "TEXT DEFAULT ''")):
            if column not in student_columns:
                connection.execute(f"ALTER TABLE students ADD COLUMN {column} {definition}")
        conduct_columns = {row["name"] for row in connection.execute("PRAGMA table_info(conduct_evaluations)")}
        if "dimensions" not in conduct_columns:
            connection.execute("ALTER TABLE conduct_evaluations ADD COLUMN dimensions TEXT NOT NULL DEFAULT '{}'")
        if "evaluation_date" not in conduct_columns:
            connection.execute("ALTER TABLE conduct_evaluations ADD COLUMN evaluation_date TEXT NOT NULL DEFAULT ''")
        # If `groups` was created with a global UNIQUE(name) constraint (legacy),
        # recreate it so uniqueness is per-teacher: UNIQUE(teacher_id, name).
        row = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='groups'").fetchone()
        if row:
            create_sql = (row['sql'] or '').upper()
            if 'UNIQUE' in create_sql and 'NAME' in create_sql and 'TEACHER_ID' not in create_sql:
                connection.execute("ALTER TABLE groups RENAME TO groups_old")
                connection.execute("""
                CREATE TABLE groups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    teacher_id INTEGER,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP
                );
                """)
                connection.execute("INSERT INTO groups(id,name,teacher_id,created_at) SELECT id,name,teacher_id,created_at FROM groups_old")
                connection.execute("DROP TABLE groups_old")
        # Ensure a per-teacher unique index on (teacher_id, name)
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_groups_teacher_name ON groups(teacher_id,name)")
        # Create subjects, classes, teacher roles and assignments to support shared students and subjects
        connection.executescript("""
        CREATE TABLE IF NOT EXISTS subjects (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            grade TEXT DEFAULT '', year INTEGER DEFAULT NULL, created_by INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS classes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, subject_id INTEGER NOT NULL,
            name TEXT NOT NULL, grade TEXT DEFAULT '', year INTEGER DEFAULT NULL, section TEXT DEFAULT '', group_id INTEGER,
            teacher_id INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(subject_id) REFERENCES subjects(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS student_classes (
            student_id INTEGER NOT NULL, class_id INTEGER NOT NULL,
            PRIMARY KEY(student_id,class_id),
            FOREIGN KEY(student_id) REFERENCES students(id) ON DELETE CASCADE,
            FOREIGN KEY(class_id) REFERENCES classes(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS teacher_roles (
            teacher_id INTEGER NOT NULL UNIQUE, role TEXT NOT NULL DEFAULT 'teacher',
            FOREIGN KEY(teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS teacher_capabilities (
            teacher_id INTEGER NOT NULL, capability TEXT NOT NULL,
            PRIMARY KEY(teacher_id, capability),
            FOREIGN KEY(teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS teacher_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            teacher_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            previous_name TEXT NOT NULL DEFAULT '',
            new_name TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            changed_by INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS teacher_employment_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            teacher_id INTEGER NOT NULL,
            previous_status TEXT NOT NULL DEFAULT '',
            new_status TEXT NOT NULL,
            start_date TEXT DEFAULT '', end_date TEXT DEFAULT '', reentry_date TEXT DEFAULT '',
            reason TEXT DEFAULT '', changed_by INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS assignments (
            teacher_id INTEGER NOT NULL, subject_id INTEGER NOT NULL,
            PRIMARY KEY(teacher_id,subject_id),
            FOREIGN KEY(teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
            FOREIGN KEY(subject_id) REFERENCES subjects(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS exams (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            teacher_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            description TEXT DEFAULT '',
            subject TEXT DEFAULT '',
            grade TEXT DEFAULT '',
            total_points REAL NOT NULL DEFAULT 40,
            questions_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
        );
        """)
        exam_columns = {row["name"] for row in connection.execute("PRAGMA table_info(exams)")}
        for column, definition in (("section", "TEXT DEFAULT ''"), ("partial", "TEXT DEFAULT ''"), ("exam_date", "TEXT DEFAULT ''"), ("academic_year", "TEXT DEFAULT ''")):
            if column not in exam_columns:
                connection.execute(f"ALTER TABLE exams ADD COLUMN {column} {definition}")
        class_columns = {row["name"] for row in connection.execute("PRAGMA table_info(classes)")}
        if "section" not in class_columns:
            connection.execute("ALTER TABLE classes ADD COLUMN section TEXT DEFAULT ''")
        class_columns = {row["name"] for row in connection.execute("PRAGMA table_info(classes)")}
        if "group_id" not in class_columns:
            connection.execute("ALTER TABLE classes ADD COLUMN group_id INTEGER")
        if "display_order" not in class_columns:
            connection.execute("ALTER TABLE classes ADD COLUMN display_order INTEGER")
        audit_columns = {row["name"] for row in connection.execute("PRAGMA table_info(grade_audit)")}
        if "actor_teacher_id" not in audit_columns:
            connection.execute("ALTER TABLE grade_audit ADD COLUMN actor_teacher_id INTEGER")
        # Migrate partial_grades to include subject_id and ensure uniqueness per (student, partial, subject)
        pg_columns = {row["name"] for row in connection.execute("PRAGMA table_info(partial_grades)")}
        if "subject_id" not in pg_columns:
            # copy existing rows
            old_rows = list(connection.execute("SELECT * FROM partial_grades"))
            connection.execute("ALTER TABLE partial_grades RENAME TO partial_grades_old")
            connection.execute("""
            CREATE TABLE partial_grades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                partial INTEGER NOT NULL CHECK(partial BETWEEN 1 AND 4),
                subject_id INTEGER,
                teacher_id INTEGER,
                work1 REAL DEFAULT 0, work2 REAL DEFAULT 0, work3 REAL DEFAULT 0, work4 REAL DEFAULT 0,
                work5 REAL DEFAULT 0, work6 REAL DEFAULT 0, exam REAL DEFAULT 0,
                exam_date TEXT DEFAULT '', recovery_type TEXT DEFAULT '', recovery_score REAL DEFAULT 0,
                recovery_date TEXT DEFAULT '', status TEXT DEFAULT 'En proceso', attendance REAL DEFAULT 0,
                comments TEXT DEFAULT '', work1_date TEXT DEFAULT '', work2_date TEXT DEFAULT '', work3_date TEXT DEFAULT '', work4_date TEXT DEFAULT '', work5_date TEXT DEFAULT '', work6_date TEXT DEFAULT '',
                UNIQUE(student_id, partial, subject_id),
                FOREIGN KEY(student_id) REFERENCES students(id) ON DELETE CASCADE
            );
            """)
            for row in old_rows:
                # preserve existing columns, subject_id and teacher_id will be NULL for migrated rows
                cols = [row["student_id"], row["partial"], None, None, row["work1"], row["work2"], row["work3"], row["work4"], row.get("work5", 0), row.get("work6", 0), row.get("exam", 0), row.get("exam_date", ""), row.get("recovery_type", ""), row.get("recovery_score", 0), row.get("recovery_date", ""), row.get("status", "En proceso"), row.get("attendance", 0), row.get("comments", ""), row.get("work1_date", ""), row.get("work2_date", ""), row.get("work3_date", ""), row.get("work4_date", ""), row.get("work5_date", ""), row.get("work6_date", "")]
                connection.execute("""
                INSERT INTO partial_grades(student_id,partial,subject_id,teacher_id,work1,work2,work3,work4,work5,work6,exam,exam_date,recovery_type,recovery_score,recovery_date,status,attendance,comments,work1_date,work2_date,work3_date,work4_date,work5_date,work6_date)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, cols)
            connection.execute("DROP TABLE partial_grades_old")
        # Keep Director and Admin/Soporte as separate accounts. Older versions
        # used the first account for both roles; migrate that account to the
        # fixed Director and create a dedicated full-access support account.
        director = connection.execute(
            """SELECT t.id FROM teachers t JOIN teacher_roles r ON r.teacher_id=t.id
               WHERE r.role='director' ORDER BY t.id LIMIT 1""",
        ).fetchone()
        legacy_admin = connection.execute(
            """SELECT id FROM teachers
               WHERE is_admin=1 AND COALESCE(account_type,'') <> 'Admin / Soporte'
               ORDER BY id LIMIT 1""",
        ).fetchone()
        if not director and legacy_admin:
            director = legacy_admin
            connection.execute(
                "UPDATE teachers SET is_admin=0, account_type='Director' WHERE id=?",
                (director["id"],),
            )
            connection.execute(
                "INSERT INTO teacher_roles(teacher_id,role) VALUES(?, 'director') "
                "ON CONFLICT(teacher_id) DO UPDATE SET role='director'",
                (director["id"],),
            )

        support = connection.execute(
            """SELECT t.id FROM teachers t
               LEFT JOIN teacher_roles r ON r.teacher_id=t.id
               WHERE t.is_admin=1 OR r.role='admin_support' OR t.account_type='Admin / Soporte'
               ORDER BY t.id LIMIT 1""",
        ).fetchone()
        if not support:
            connection.execute(
                """INSERT INTO teachers(name,password,account_type,is_admin)
                   VALUES(?,?, 'Admin / Soporte', 1)""",
                ("admin", generate_password_hash("admin123")),
            )
            support = connection.execute(
                "SELECT id FROM teachers WHERE name='admin' AND is_admin=1 ORDER BY id DESC LIMIT 1",
            ).fetchone()
        else:
            connection.execute(
                "UPDATE teachers SET is_admin=1, account_type='Admin / Soporte' WHERE id=?",
                (support["id"],),
            )
        connection.execute(
            "INSERT INTO teacher_roles(teacher_id,role) VALUES(?, 'admin_support') "
            "ON CONFLICT(teacher_id) DO UPDATE SET role='admin_support'",
            (support["id"],),
        )
        if not connection.execute("SELECT 1 FROM teacher_settings WHERE teacher_id=?", (support["id"],)).fetchone():
            connection.execute("INSERT INTO teacher_settings(teacher_id,teacher_name,group_name) VALUES(?,?,?)",
                               (support["id"], "Admin / Soporte", "Grupo"))
        # Use the Director as owner for legacy records when available.
        teacher_id = (director or support)["id"]
        if not connection.execute("SELECT 1 FROM teacher_settings WHERE teacher_id=?", (teacher_id,)).fetchone():
            connection.execute("INSERT INTO teacher_settings(teacher_id,teacher_name,group_name) VALUES(?,?,?)",
                               (teacher_id, "Director", "Grupo"))
        connection.execute("""
            UPDATE teacher_roles SET role='secretary'
            WHERE teacher_id IN (
                SELECT id FROM teachers WHERE is_admin=0 AND account_type='Secretaría'
            )
        """)
        connection.execute("INSERT OR IGNORE INTO teacher_capabilities(teacher_id,capability) SELECT teacher_id,role FROM teacher_roles")
        # Assign existing groups and students to the default teacher if unset
        connection.execute("UPDATE groups SET teacher_id=? WHERE teacher_id IS NULL", (teacher_id,))
        connection.execute("UPDATE students SET teacher_id=? WHERE teacher_id IS NULL", (teacher_id,))

        # Academic architecture v2.  The legacy tables above remain temporarily
        # for route compatibility while the UI is migrated to this normalized model.
        connection.executescript("""
        CREATE TABLE IF NOT EXISTS academic_years (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            year INTEGER NOT NULL UNIQUE,
            start_date TEXT DEFAULT '', end_date TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS grades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL, code TEXT NOT NULL UNIQUE, level TEXT DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS sections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            academic_year_id INTEGER NOT NULL, grade_id INTEGER NOT NULL,
            name TEXT NOT NULL, shift TEXT DEFAULT '', teacher_guide_id INTEGER,
            active INTEGER NOT NULL DEFAULT 1,
            UNIQUE(academic_year_id, grade_id, name),
            FOREIGN KEY(academic_year_id) REFERENCES academic_years(id),
            FOREIGN KEY(grade_id) REFERENCES grades(id),
            FOREIGN KEY(teacher_guide_id) REFERENCES teachers(id)
        );
        CREATE TABLE IF NOT EXISTS enrollments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL, academic_year_id INTEGER NOT NULL,
            section_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'active',
            enrollment_date TEXT DEFAULT '', withdrawal_date TEXT DEFAULT '',
            UNIQUE(student_id, academic_year_id),
            FOREIGN KEY(student_id) REFERENCES students(id),
            FOREIGN KEY(academic_year_id) REFERENCES academic_years(id),
            FOREIGN KEY(section_id) REFERENCES sections(id)
        );
        CREATE TABLE IF NOT EXISTS subject_catalog (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT NOT NULL UNIQUE, name TEXT NOT NULL, area TEXT DEFAULT '',
            description TEXT DEFAULT '', active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS academic_offerings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            academic_year_id INTEGER NOT NULL, grade_id INTEGER NOT NULL,
            subject_id INTEGER NOT NULL, modality TEXT DEFAULT '',
            display_order INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
            UNIQUE(academic_year_id, grade_id, subject_id, modality),
            FOREIGN KEY(academic_year_id) REFERENCES academic_years(id),
            FOREIGN KEY(grade_id) REFERENCES grades(id),
            FOREIGN KEY(subject_id) REFERENCES subject_catalog(id)
        );
        CREATE TABLE IF NOT EXISTS section_subjects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            section_id INTEGER NOT NULL, academic_offering_id INTEGER NOT NULL,
            display_order INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
            UNIQUE(section_id, academic_offering_id),
            FOREIGN KEY(section_id) REFERENCES sections(id),
            FOREIGN KEY(academic_offering_id) REFERENCES academic_offerings(id)
        );
        CREATE TABLE IF NOT EXISTS evaluation_periods (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            academic_year_id INTEGER NOT NULL, code TEXT NOT NULL, name TEXT NOT NULL,
            type TEXT NOT NULL DEFAULT 'period', display_order INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1,
            UNIQUE(academic_year_id, code),
            FOREIGN KEY(academic_year_id) REFERENCES academic_years(id)
        );
        CREATE TABLE IF NOT EXISTS assessments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            enrollment_id INTEGER NOT NULL, section_subject_id INTEGER NOT NULL,
            evaluation_period_id INTEGER NOT NULL, numeric_value REAL,
            qualitative_code TEXT DEFAULT '', observations TEXT DEFAULT '',
            created_by INTEGER, updated_by INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(enrollment_id, section_subject_id, evaluation_period_id),
            CHECK(numeric_value IS NULL OR (numeric_value >= 0 AND numeric_value <= 100)),
            FOREIGN KEY(enrollment_id) REFERENCES enrollments(id),
            FOREIGN KEY(section_subject_id) REFERENCES section_subjects(id),
            FOREIGN KEY(evaluation_period_id) REFERENCES evaluation_periods(id)
        );
        CREATE TABLE IF NOT EXISTS final_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT, enrollment_id INTEGER NOT NULL,
            section_subject_id INTEGER NOT NULL, numeric_value REAL,
            qualitative_code TEXT DEFAULT '', status TEXT DEFAULT '', observations TEXT DEFAULT '',
            UNIQUE(enrollment_id, section_subject_id),
            FOREIGN KEY(enrollment_id) REFERENCES enrollments(id),
            FOREIGN KEY(section_subject_id) REFERENCES section_subjects(id)
        );
        CREATE TABLE IF NOT EXISTS grade_change_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, assessment_id INTEGER NOT NULL,
            user_id INTEGER, previous_numeric REAL, new_numeric REAL,
            previous_qualitative TEXT DEFAULT '', new_qualitative TEXT DEFAULT '',
            reason TEXT DEFAULT '', created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(assessment_id) REFERENCES assessments(id)
        );
        CREATE TABLE IF NOT EXISTS reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT, enrollment_id INTEGER NOT NULL,
            report_type TEXT NOT NULL, academic_year_id INTEGER NOT NULL,
            generated_at TEXT DEFAULT CURRENT_TIMESTAMP, generated_by INTEGER, version INTEGER NOT NULL DEFAULT 1,
            FOREIGN KEY(enrollment_id) REFERENCES enrollments(id),
            FOREIGN KEY(academic_year_id) REFERENCES academic_years(id)
        );
        CREATE TABLE IF NOT EXISTS qualitative_scales (
            id INTEGER PRIMARY KEY AUTOINCREMENT, academic_year_id INTEGER,
            code TEXT NOT NULL, name TEXT NOT NULL, description TEXT DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1,
            UNIQUE(academic_year_id, code),
            FOREIGN KEY(academic_year_id) REFERENCES academic_years(id)
        );
        """)
        # Keep the initial catalog available, while leaving every entry fully
        # editable or deactivatable from the admin UI.
        default_subjects = [
            ('MAT', 'Matemática', 'Científica'),
            ('LL', 'Lengua y Literatura', 'Comunicativa'),
            ('CN', 'Ciencias Naturales', 'Científica'),
            ('CS', 'Ciencias Sociales', 'Social'),
            ('LE', 'Lengua Extranjera', 'Comunicativa'),
            ('EF', 'Educación Física y Práctica Deportiva', 'Desarrollo personal'),
            ('CV', 'Creciendo en Valores', 'Formación ciudadana'),
            ('AEP', 'Educación para Aprender, Emprender y Prosperar', 'Emprendimiento'),
            ('TAC', 'Talleres de Arte y Cultura', 'Arte y cultura'),
            ('CON', 'Conducta', 'Desempeño personal y ciudadano'),
        ]
        for code, name, area in default_subjects:
            connection.execute(
                'INSERT OR IGNORE INTO subject_catalog(code,name,area) VALUES(?,?,?)',
                (code, name, area),
            )


def settings(teacher_id=None):
    with db() as connection:
        teacher_id = teacher_id or session.get("teacher_id")
        admin_row = connection.execute("""
            SELECT ts.* FROM teacher_settings ts
            JOIN teachers t ON t.id=ts.teacher_id
            WHERE t.is_admin=1 ORDER BY t.id LIMIT 1
        """).fetchone()
        if teacher_id:
            row = connection.execute("SELECT * FROM teacher_settings WHERE teacher_id=?", (teacher_id,)).fetchone()
            if row:
                values = dict(row)
                if admin_row:
                    values["school_name"] = admin_row["school_name"]
                    values["logo_filename"] = admin_row["logo_filename"]
                return values
        fallback = admin_row or connection.execute("SELECT * FROM teacher_settings ORDER BY id LIMIT 1").fetchone()
        if teacher_id and fallback:
            teacher = connection.execute("SELECT name FROM teachers WHERE id=?", (teacher_id,)).fetchone()
            if teacher:
                values = dict(fallback)
                values["teacher_name"] = teacher["name"]
                return values
        return fallback


CONDUCT_LABEL_DEFAULTS = {"responsibility":"Responsabilidad", "discipline":"Disciplina", "respect":"Respeto", "punctuality":"Puntualidad", "participation":"Participación", "order":"Orden y aseo", "solidarity":"Solidaridad", "teamwork":"Trabajo en equipo", "tasks":"Cumplimiento de tareas"}
CONDUCT_DIMENSION_KEYS = tuple(CONDUCT_LABEL_DEFAULTS)

def conduct_labels():
    values = settings() or {}
    # `settings()` normalmente devuelve un sqlite3.Row; convertirlo a dict
    # permite usar `.get()` tanto con filas de SQLite como con valores fallback.
    values = dict(values)
    try: saved = json.loads(values.get("conduct_labels") or "{}")
    except (TypeError, ValueError): saved = {}
    return {**CONDUCT_LABEL_DEFAULTS, **{k: v for k, v in saved.items() if k in CONDUCT_LABEL_DEFAULTS and v.strip()}}


def attendance_conduct_percent(connection, student_id, partial):
    """Return the attendance contribution for this student and partial.

    Attendance is a 40-day component of conduct.  Scope it to the student's
    current group and cap the count so duplicate/imported dates can never
    inflate conduct beyond its 10-point contribution.
    """
    row = connection.execute("""
        SELECT COUNT(DISTINCT ar.attendance_date) AS present
        FROM attendance_records ar
        JOIN students s ON s.id=? AND s.group_id=ar.group_id
        WHERE ar.student_id=? AND ar.partial=? AND ar.status='P'
    """, (student_id, student_id, partial)).fetchone()
    present = min(40, int(row["present"] or 0))
    return round(present * 100 / 40, 2)


def partial_name(partial):
    return f"Parcial {['', 'I', 'II', 'III', 'IV'][partial]}"


def qualitative_learning_label(value):
    """Equivalencia cualitativa oficial SNEPA/MINED para el aprendizaje."""
    if value is None:
        return "Sin registro"
    value = float(value)
    if value >= 90:
        return "AA"
    if value >= 76:
        return "AS"
    if value >= 60:
        return "AF"
    return "AI"


def mined_subject_order(name):
    """Orden de sábana/boletín según la secuencia MINED de secundaria."""
    normalized = " ".join((name or "").lower().replace("á", "a").replace("é", "e").replace("í", "i").replace("ó", "o").replace("ú", "u").replace("/", " ").replace(",", " ").split())
    order = (
        "lengua y literatura", "matematica", "matematicas",
        "lengua extranjera", "ingles", "frances",
        "ciencias naturales", "ccnn", "ciencias sociales", "estudios sociales",
        "educacion cristiana", "creciendo en valores",
        "educacion fisica", "educacion fisica y practica deportiva",
        "intro fisica", "introfisic",
        "talleres de arte y cultura", "tac", "educacion para aprender",
        "derechos y dignidad de la mujer", "dignidad mujer",
        "conducta",
    )
    for index, prefix in enumerate(order):
        if normalized.startswith(prefix):
            return (index, normalized)
    return (len(order), normalized)


def safe_number(value, default=0.0):
    """Convert stored/form values without allowing NaN or infinity into totals."""
    try:
        number = float(value or 0)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def grade_value(row):
    return round(sum(safe_number(row[f"work{i}"]) for i in range(1, 7)) + safe_number(row["exam"]), 2)


def accumulated_value(row):
    return round(sum(safe_number(row[f"work{i}"]) for i in range(1, 7)), 2)


def total_partials(partials):
    return round(sum(row["result"] for row in partials.values()), 2)


def applied_grade(row):
    accumulated = accumulated_value(row)
    original = grade_value(row)
    return round(accumulated + applied_exam(row), 2)


def applied_exam(row):
    original = safe_number(row.get("exam"))
    recovery = safe_number(row.get("recovery_score"))
    accumulated = accumulated_value(row)
    if row.get("recovery_type") and accumulated > 50:
        return round(max(original, min(recovery, 40)), 2)
    return round(original, 2)


def subject_summary(student_id, subject_id):
    with db() as connection:
        rows = connection.execute("SELECT * FROM partial_grades WHERE student_id=? AND subject_id=? ORDER BY partial", (student_id, subject_id)).fetchall()
    partials = {}
    for row in rows:
        item = {**dict(row), "accumulated": accumulated_value(row), "original_result": grade_value(row)}
        item["result"] = applied_grade(item)
        partials[row["partial"]] = item
    return partials, total_partials(partials)


def summary(student):
    with db() as connection:
        rows = connection.execute("SELECT * FROM partial_grades WHERE student_id=? ORDER BY subject_id, partial", (student["id"],)).fetchall()
    subjects = {}
    for row in rows:
        sid = row["subject_id"] or 0
        if sid not in subjects:
            subjects[sid] = {"partials": {}, "total": 0}
        item = {**dict(row), "accumulated": accumulated_value(row), "original_result": grade_value(row)}
        item["result"] = applied_grade(item)
        subjects[sid]["partials"][row["partial"]] = item
    # compute totals per subject and overall
    overall = 0
    for sid, data in subjects.items():
        total = sum(item["result"] for item in data["partials"].values())
        data["total"] = total
        overall += total
    return subjects, overall


def get_teacher_role(teacher_id):
    with db() as connection:
        row = connection.execute("SELECT role FROM teacher_roles WHERE teacher_id=?", (teacher_id,)).fetchone()
    return row["role"] if row else "teacher"


def teacher_has_capability(teacher_id, capability):
    if not teacher_id:
        return False
    if capability == "admin":
        return teacher_is_admin(teacher_id)
    with db() as connection:
        return bool(connection.execute("SELECT 1 FROM teacher_capabilities WHERE teacher_id=? AND capability=?", (teacher_id, capability)).fetchone())


def teacher_is_director(teacher_id=None):
    return teacher_has_capability(teacher_id or session.get("teacher_id"), "director")


def teacher_is_admin(teacher_id=None):
    teacher_id = teacher_id or session.get("teacher_id")
    if not teacher_id:
        return False
    with db() as connection:
        row = connection.execute("SELECT is_admin FROM teachers WHERE id=?", (teacher_id,)).fetchone()
    return bool(row and row["is_admin"])


def teacher_is_secretary(teacher_id=None):
    return get_teacher_role(teacher_id or session.get("teacher_id")) == "secretary"


def current_teacher_info():
    teacher_id = session.get("teacher_id")
    if not teacher_id or session.get("role") != "teacher":
        return None
    with db() as connection:
        row = connection.execute("SELECT t.name,t.email,t.is_admin,COALESCE(r.role,'teacher') AS role FROM teachers t LEFT JOIN teacher_roles r ON r.teacher_id=t.id WHERE t.id=?", (teacher_id,)).fetchone()
    if not row:
        return None
    role_label = "Admin / Soporte" if row["is_admin"] else {"director": "Director", "secretary": "Secretaría", "guide": "Docente guía", "teacher": "Docente guía"}.get(row["role"], "Docente")
    return {**dict(row), "role_label": role_label}


def is_guide_teacher(teacher_id=None):
    teacher_id = teacher_id or session.get("teacher_id")
    return bool(teacher_id and not teacher_is_admin(teacher_id) and teacher_has_capability(teacher_id, "guide"))


def teacher_has_class_access(student_id, teacher_id=None):
    teacher_id = teacher_id or session.get("teacher_id")
    if not teacher_id:
        return False
    with db() as connection:
        row = connection.execute("""
            SELECT 1 FROM student_classes sc
            JOIN classes c ON c.id=sc.class_id
            WHERE sc.student_id=? AND c.teacher_id=?
            LIMIT 1
        """, (student_id, teacher_id)).fetchone()
    return bool(row)


def teacher_scope_group_ids(teacher_id):
    with db() as connection:
        teacher = connection.execute(
            "SELECT grade,section FROM teachers WHERE id=?",
            (teacher_id,),
        ).fetchone()
        if not teacher:
            return []

        grades = {
            value.strip().lower()
            for value in (teacher["grade"] or "").split(",")
            if value.strip()
        }
        sections = {
            value.strip().upper()
            for value in (teacher["section"] or "").split(",")
            if value.strip()
        }
        primary_grades = {
            "primaria", "educación primaria", "educacion primaria",
            "1ro", "2do", "3ro", "4to", "5to", "6to",
        }
        groups = connection.execute(
            "SELECT id,grade,section,teacher_id FROM groups",
        ).fetchall()

    scoped_group_ids = []
    for group in groups:
        if group["teacher_id"] == teacher_id:
            scoped_group_ids.append(group["id"])
            continue
        group_grade = (group["grade"] or "").strip().lower()
        group_section = (group["section"] or "").strip().upper()
        matches_grade = (
            group_grade in grades
            or ("primaria" in grades and group_grade in primary_grades)
        )
        matches_section = not sections or group_section in sections
        if matches_grade and matches_section:
            scoped_group_ids.append(group["id"])
    return scoped_group_ids


def group_enrollment_class_options(group_id):
    with db() as connection:
        group = connection.execute(
            "SELECT grade, section, academic_year FROM groups WHERE id=?",
            (group_id,),
        ).fetchone()
        if not group:
            return []
        grade = (group["grade"] or "").strip()
        section = (group["section"] or "").strip().upper()
        year = group["academic_year"]
        rows = connection.execute(
            """
            SELECT DISTINCT c.id, c.name, c.display_order, c.grade, c.section, c.year AS academic_year,
                   s.name AS subject_name, t.name AS teacher_name
            FROM classes c
            JOIN subjects s ON s.id=c.subject_id
            LEFT JOIN teachers t ON t.id=c.teacher_id
            WHERE c.group_id=?
               OR (
                    c.year=?
                    AND c.grade=?
                    AND (? = '' OR c.section=? OR c.section IS NULL)
               )
            ORDER BY c.name
            """,
            (group_id, year, grade, section, section),
        ).fetchall()
    return sorted(rows, key=lambda row: (row["display_order"] if row["display_order"] is not None else 9999, mined_subject_order(row["subject_name"] or row["name"])))


def teacher_can_access_student(student_id, teacher_id=None):
    teacher_id = teacher_id or session.get("teacher_id")
    if not teacher_id:
        return False
    if teacher_is_admin(teacher_id):
        return True
    if teacher_is_director(teacher_id):
        return True
    if teacher_is_secretary(teacher_id):
        with db() as connection:
            return bool(connection.execute("SELECT 1 FROM students WHERE id=?", (student_id,)).fetchone())
    if get_teacher_role(teacher_id) not in ("guide", "teacher"):
        return False
    group_ids = teacher_scope_group_ids(teacher_id)
    with db() as connection:
        student = connection.execute(
            "SELECT group_id,teacher_id FROM students WHERE id=?",
            (student_id,),
        ).fetchone()
    return bool(
        student
        and (
            student["group_id"] in group_ids
            or (student["group_id"] is None and student["teacher_id"] == teacher_id)
        )
    )


def teacher_can_access_class(class_id, teacher_id=None):
    teacher_id = teacher_id or session.get("teacher_id")
    if not teacher_id:
        return False
    if teacher_is_admin(teacher_id):
        return True
    if get_teacher_role(teacher_id) == "guide":
        with db() as connection:
            row = connection.execute("""
                SELECT 1 FROM classes c JOIN groups g ON g.id=c.group_id
                WHERE c.id=? AND g.teacher_id=?
            """, (class_id, teacher_id)).fetchone()
        return bool(row)
    with db() as connection:
        row = connection.execute("SELECT teacher_id FROM classes WHERE id=?", (class_id,)).fetchone()
    return bool(row and row["teacher_id"] == teacher_id)


def get_teacher_subjects(teacher_id=None):
    teacher_id = teacher_id or session.get("teacher_id")
    if not teacher_id:
        return []
    with db() as connection:
        if teacher_is_admin(teacher_id):
            return connection.execute("""
                SELECT DISTINCT s.*
                FROM subjects s
                JOIN subject_catalog sc
                    ON sc.name=s.name COLLATE NOCASE AND sc.active=1
                ORDER BY s.name
            """).fetchall()
        if get_teacher_role(teacher_id) == "guide":
            assigned_subjects = connection.execute("""
                SELECT DISTINCT s.*
                FROM subjects s
                JOIN assignments a ON a.subject_id=s.id
                WHERE a.teacher_id=?
                ORDER BY s.name
            """, (teacher_id,)).fetchall()
            if assigned_subjects:
                return assigned_subjects
            return connection.execute("""
                SELECT DISTINCT s.*
                FROM subjects s
                JOIN classes c ON c.subject_id=s.id
                JOIN groups g ON g.id=c.group_id AND g.teacher_id=?
                ORDER BY s.name
            """, (teacher_id,)).fetchall()
        return connection.execute("""
            SELECT s.* FROM subjects s
            JOIN assignments a ON a.subject_id=s.id
            WHERE a.teacher_id=?
            ORDER BY s.name
        """, (teacher_id,)).fetchall()


def get_teacher_subjects_for_student(student_id, teacher_id=None):
    """Materias disponibles para registrar notas dentro del grupo del docente."""
    teacher_id = teacher_id or session.get("teacher_id")
    if not teacher_id:
        return []
    with db() as connection:
        if teacher_is_admin(teacher_id):
            return connection.execute("SELECT * FROM subjects ORDER BY name").fetchall()
        if teacher_is_secretary(teacher_id):
            return connection.execute("""
                SELECT DISTINCT s.*
                FROM subjects s
                WHERE EXISTS (
                    SELECT 1 FROM partial_grades pg
                    WHERE pg.subject_id=s.id AND pg.student_id=?
                ) OR EXISTS (
                    SELECT 1 FROM student_classes sc
                    JOIN classes c ON c.id=sc.class_id
                    WHERE sc.student_id=? AND c.subject_id=s.id
                )
            ORDER BY s.name
            """, (student_id, student_id)).fetchall()
        if teacher_is_director(teacher_id):
            return connection.execute("SELECT * FROM subjects ORDER BY name").fetchall()
        if is_guide_teacher(teacher_id):
            return connection.execute("""
                SELECT DISTINCT s.*
                FROM subjects s
                WHERE EXISTS (
                    SELECT 1 FROM classes c
                    WHERE c.subject_id=s.id AND c.teacher_id=? AND c.group_id=(
                        SELECT group_id FROM students WHERE id=?
                    )
                ) OR EXISTS (
                    SELECT 1 FROM partial_grades pg
                    WHERE pg.subject_id=s.id AND pg.student_id=?
                )
                ORDER BY s.name
            """, (teacher_id, student_id, student_id)).fetchall()
        return connection.execute("""
            SELECT DISTINCT s.*
            FROM subjects s
            JOIN classes c ON c.subject_id=s.id AND c.teacher_id=?
            JOIN student_classes sc ON sc.class_id=c.id AND sc.student_id=?
            ORDER BY s.name
        """, (teacher_id, student_id)).fetchall()


def teacher_can_access_subject_for_student(student_id, subject_id, teacher_id=None):
    teacher_id = teacher_id or session.get("teacher_id")
    if not teacher_id or not teacher_can_access_student(student_id, teacher_id):
        return False
    if teacher_is_admin(teacher_id):
        return True
    if teacher_is_director(teacher_id):
        return True
    if teacher_is_secretary(teacher_id):
        return any(
            subject["id"] == subject_id
            for subject in get_teacher_subjects_for_student(student_id, teacher_id)
        )
    if get_teacher_role(teacher_id) not in ("guide", "teacher"):
        return False
    return any(
        subject["id"] == subject_id
        for subject in get_teacher_subjects_for_student(student_id, teacher_id)
    )


def teacher_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("role") != "teacher" or not session.get("teacher_id"):
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def report_access_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        teacher_id = session.get("teacher_id")
        if (session.get("role") != "teacher" or not teacher_id
                or not (teacher_is_admin(teacher_id) or is_guide_teacher(teacher_id)
                        or teacher_is_secretary(teacher_id))):
            flash("No tienes permiso para consultar o imprimir estos reportes.", "error")
            return redirect(url_for("index"))
        return view(*args, **kwargs)
    return wrapped


def guide_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        teacher_id = session.get("teacher_id")
        if session.get("role") != "teacher" or not is_guide_teacher(teacher_id):
            flash("Acceso restringido al docente guía.", "error")
            return redirect(url_for("index"))
        return view(*args, **kwargs)
    return wrapped


def academic_view_required(view):
    """Permite consultar información académica a cualquier cuenta docente."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("role") != "teacher" or not session.get("teacher_id"):
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        teacher_id = session.get("teacher_id")
        if session.get("role") != "teacher" or not teacher_is_admin(teacher_id):
            flash("Solo el administrador puede gestionar las cuentas docentes.", "error")
            return redirect(url_for("index"))
        return view(*args, **kwargs)
    return wrapped


def director_or_admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        teacher_id = session.get("teacher_id")
        if session.get("role") != "teacher" or not (teacher_is_admin(teacher_id) or teacher_is_director(teacher_id)):
            flash("Solo el administrador o el director pueden gestionar la estructura académica.", "error")
            return redirect(url_for("index"))
        return view(*args, **kwargs)
    return wrapped


def create_database_backup(label="manual"):
    backup_dir = os.path.join(BASE_DIR, "data", "backups")
    os.makedirs(backup_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = os.path.join(backup_dir, f"notas-{label}-{stamp}.db")
    if os.path.isfile(DB_PATH):
        shutil.copy2(DB_PATH, backup_path)
    return backup_path


def reset_academic_data():
    with db() as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        admin = connection.execute(
            "SELECT * FROM teachers WHERE is_admin=1 OR account_type='Admin / Soporte' ORDER BY is_admin DESC,id LIMIT 1",
        ).fetchone()
        if not admin:
            connection.execute("INSERT INTO teachers(name,email,password,is_admin) VALUES(?,?,?,1)", ("admin", "", generate_password_hash("admin123")))
            admin = connection.execute("SELECT * FROM teachers WHERE is_admin=1 ORDER BY id LIMIT 1").fetchone()
        admin_id = admin["id"]
        for table in (
            "student_classes", "partial_grades", "conduct_evaluations", "grade_audit", "grade_change_audit",
            "grades", "final_results", "assessments", "reports", "enrollments",
            "assignments", "section_subjects", "classes", "students", "groups",
            "academic_offerings", "sections", "academic_years", "evaluation_periods",
            "qualitative_scales", "subjects", "subject_catalog",
        ):
            connection.execute(f"DELETE FROM {table}")
        connection.execute("DELETE FROM teacher_capabilities")
        connection.execute("DELETE FROM teacher_employment_history")
        connection.execute("DELETE FROM teacher_history")
        connection.execute("DELETE FROM teacher_settings WHERE teacher_id<>?", (admin_id,))
        connection.execute("DELETE FROM teacher_roles WHERE teacher_id<>?", (admin_id,))
        connection.execute("DELETE FROM teachers WHERE id<>?", (admin_id,))
        connection.execute("DELETE FROM sqlite_sequence")
        connection.execute("UPDATE teachers SET is_admin=1,account_type='Admin / Soporte' WHERE id=?", (admin_id,))
        connection.execute("INSERT INTO teacher_roles(teacher_id,role) VALUES(?, 'admin_support') ON CONFLICT(teacher_id) DO UPDATE SET role='admin_support'", (admin_id,))
        connection.execute("INSERT OR IGNORE INTO teacher_capabilities(teacher_id,capability) VALUES(?, 'admin_support')", (admin_id,))
        connection.execute("UPDATE teacher_settings SET teacher_name=?,group_name='Grupo',evaluation_criteria='',school_name='Colegio',logo_filename='' WHERE teacher_id=?", (admin["name"], admin_id))
        if not connection.execute("SELECT 1 FROM teacher_settings WHERE teacher_id=?", (admin_id,)).fetchone():
            connection.execute("INSERT INTO teacher_settings(teacher_id,teacher_name,group_name) VALUES(?,?,?)", (admin_id, admin["name"], "Grupo"))
        connection.execute("PRAGMA foreign_keys=ON")


def setup_level():
    """Nivel del asistente. Las cuentas deben quedar completas antes de lo académico."""
    with db() as connection:
        guides = connection.execute("SELECT COUNT(*) AS n FROM teachers t JOIN teacher_roles r ON r.teacher_id=t.id WHERE t.is_admin=0 AND r.role='guide'").fetchone()["n"]
        groups = connection.execute("SELECT COUNT(*) AS n FROM groups").fetchone()["n"]
        active_catalog_subjects = connection.execute("SELECT COUNT(*) AS n FROM subject_catalog WHERE active=1").fetchone()["n"]
        legacy_subjects = connection.execute("SELECT COUNT(*) AS n FROM subjects").fetchone()["n"]
        subjects = max(active_catalog_subjects, legacy_subjects)
        classes = connection.execute("SELECT COUNT(*) AS n FROM classes").fetchone()["n"]
        students = connection.execute("SELECT COUNT(*) AS n FROM students").fetchone()["n"]
    if guides == 0:
        return 0
    if groups == 0 or subjects == 0:
        return 1
    if classes == 0:
        return 2
    if students == 0:
        return 3
    return 4


def setup_required(level):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if teacher_is_admin(session.get("teacher_id")):
                return view(*args, **kwargs)
            current = setup_level()
            if current < level:
                destinations = {1: "teachers_view", 2: "groups", 3: "groups", 4: "groups"}
                flash("Completa primero el paso anterior del asistente para evitar datos incompletos.", "error")
                return redirect(url_for(destinations[level]))
            return view(*args, **kwargs)
        return wrapped
    return decorator


def workflow_required(*allowed_levels):
    """Permite únicamente el menú correspondiente a la etapa actual."""
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if teacher_is_admin(session.get("teacher_id")):
                return view(*args, **kwargs)
            current = setup_level()
            if current != 4 and current not in allowed_levels:
                destinations = {0: "teachers_view", 1: "groups", 2: "classes_view", 3: "groups"}
                flash("Ese menú está bloqueado hasta completar la etapa actual.", "error")
                return redirect(url_for(destinations[current]))
            return view(*args, **kwargs)
        return wrapped
    return decorator


def onboarding_accounts_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if setup_level() == 0:
            if request.args.get("onboarding") == "1":
                session["accounts_onboarding_access"] = True
            elif not session.get("accounts_onboarding_access"):
                flash("Accede a Docentes y cuentas desde el primer pendiente del checklist.", "error")
                return redirect(url_for("index"))
        return view(*args, **kwargs)
    return wrapped



@app.context_processor
def common():
    return {"partial_name": partial_name, "app_settings": settings(), "conduct_labels": conduct_labels(), "applied_exam": applied_exam, "get_teacher_role": get_teacher_role, "teacher_is_admin": teacher_is_admin, "teacher_is_director": teacher_is_director, "teacher_is_secretary": teacher_is_secretary, "get_workflow_level": setup_level, "current_teacher": current_teacher_info()}


@app.get("/login")
def login():
    if session.get("role") == "teacher":
        return redirect(url_for("index"))
    return render_template("login.html")


@app.get("/help")
@teacher_required
def help_view():
    return render_template("help.html")

@app.route("/conduct-settings", methods=["GET", "POST"])
@teacher_required
def conduct_settings():
    teacher_id = session.get("teacher_id")
    if not (teacher_is_admin(teacher_id) or is_guide_teacher(teacher_id) or teacher_is_director(teacher_id)):
        flash("No tienes permiso para editar las dimensiones de Conducta.", "error")
        return redirect(url_for("index"))
    if request.method == "POST":
        labels = {key: request.form.get(key, "").strip() or label for key, label in CONDUCT_LABEL_DEFAULTS.items()}
        with db() as connection:
            connection.execute("UPDATE teacher_settings SET conduct_labels=? WHERE teacher_id=?", (json.dumps(labels, ensure_ascii=False), teacher_id))
        flash("Nombres de dimensiones actualizados.", "success")
    return render_template("conduct_settings.html", labels=conduct_labels())


@app.route("/attendance", methods=["GET", "POST"])
@teacher_required
def attendance():
    teacher_id = session.get("teacher_id")
    if not (teacher_is_admin(teacher_id) or is_guide_teacher(teacher_id)):
        flash("Este módulo está disponible únicamente para docentes guía.", "error")
        return redirect(url_for("index"))
    allowed_ids = None if teacher_is_admin(teacher_id) else teacher_scope_group_ids(teacher_id)
    selected_start = request.values.get("start_date", datetime.now().strftime("%Y-%m-%d"))
    selected_partial = request.values.get("partial", 1, type=int)
    if selected_partial not in (1, 2, 3, 4):
        selected_partial = 1
    try:
        cursor = datetime.strptime(selected_start, "%Y-%m-%d").date()
    except ValueError:
        cursor = datetime.now().date()
        selected_start = cursor.strftime("%Y-%m-%d")
    days = []
    while len(days) < 40:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    date_values = [day.strftime("%Y-%m-%d") for day in days]
    selected_group = request.values.get("group_id", type=int)
    with db() as connection:
        groups_sql = "SELECT id,name,grade,section FROM groups"
        params = []
        if allowed_ids is not None:
            if not allowed_ids:
                groups = []
            else:
                groups = connection.execute(groups_sql + " WHERE id IN (%s) ORDER BY name" % ",".join("?" * len(allowed_ids)), allowed_ids).fetchall()
        else:
            groups = connection.execute(groups_sql + " ORDER BY name").fetchall()
        if selected_group not in {g["id"] for g in groups}:
            selected_group = groups[0]["id"] if groups else None
        if request.method == "POST" and selected_group:
            for field, status in request.form.items():
                if not field.startswith("attendance_"):
                    continue
                _, sid_text, attendance_date = field.split("_", 2)
                sid = int(sid_text)
                if status not in {"P", "A", "J", "NJ"}:
                    continue
                connection.execute("""INSERT INTO attendance_records
                    (group_id,student_id,attendance_date,status,recorded_by,partial)
                    VALUES(?,?,?,?,?,?)
                    ON CONFLICT(student_id,attendance_date,partial) DO UPDATE SET
                    group_id=excluded.group_id,status=excluded.status,recorded_by=excluded.recorded_by,partial=excluded.partial""",
                    (selected_group, sid, attendance_date, status, teacher_id, selected_partial))
            # Keep the existing attendance field in the grade partials synchronized
            # with the guide's 40-day attendance record for this group/partial.
            active_ids = connection.execute(
                "SELECT id FROM students WHERE group_id=? AND enrollment_status='active'",
                (selected_group,),
            ).fetchall()
            for student in active_ids:
                present = connection.execute("""SELECT COUNT(*) AS total FROM attendance_records
                    WHERE student_id=? AND group_id=? AND partial=?
                    AND attendance_date IN (%s) AND status='P'""" % ",".join("?" * len(date_values)),
                    [student["id"], selected_group, selected_partial] + date_values).fetchone()["total"]
                percentage = round(present * 100 / 40, 2)
                connection.execute(
                    "UPDATE partial_grades SET attendance=? WHERE student_id=? AND partial=?",
                    (percentage, student["id"], selected_partial),
                )
            flash("Registro de 40 días guardado como respaldo del grupo.", "success")
        students = connection.execute("""SELECT s.id,s.code,s.name
            FROM students s WHERE s.group_id=? AND s.enrollment_status='active' ORDER BY s.name""",
            (selected_group or 0,)).fetchall()
        records = connection.execute("""SELECT student_id,attendance_date,status
            FROM attendance_records WHERE group_id=? AND partial=? AND attendance_date IN (%s)""" % ",".join("?" * len(date_values)),
            [selected_group or 0, selected_partial] + date_values).fetchall()
    record_map = {(row["student_id"], row["attendance_date"]): row["status"] for row in records}
    student_rows = []
    for student in students:
        statuses = [record_map.get((student["id"], value), "") for value in date_values]
        counts = {code: statuses.count(code) for code in ("P", "A", "J", "NJ")}
        present = min(40, counts["P"])
        counts["P"] = present
        student_rows.append({**dict(student), "statuses": statuses, "counts": counts,
                             "present_capped": present,
                             "score": round(present * 10 / 40, 2)})
    daily_totals = [{code: sum(1 for student in student_rows if student["statuses"][index] == code)
                     for code in ("P", "A", "J", "NJ")} for index in range(40)]
    return render_template("attendance.html", groups=groups, students=students,
                           student_rows=student_rows, days=days, date_values=date_values,
                           daily_totals=daily_totals, selected_group=selected_group,
                           selected_start=selected_start, selected_partial=selected_partial)


@app.post("/login")
def login_post():
    role = request.form.get("role")
    password = request.form.get("password", "")
    if role == "teacher":
        identifier = request.form.get("identifier", "").strip()
        with db() as connection:
            teacher = None
            if identifier:
                teacher = connection.execute("SELECT * FROM teachers WHERE email=? OR name=?", (identifier, identifier)).fetchone()
                if teacher and check_password_hash(teacher["password"], password):
                    session.clear(); session["role"] = "teacher"; session["teacher_id"] = teacher["id"]
                    return redirect(url_for("index"))
        flash("Credenciales del docente incorrectas.", "error")
    else:
        flash("El acceso está disponible únicamente para docentes.", "error")
    return redirect(url_for("login"))


@app.route("/reset-admin-password", methods=["GET", "POST"])
def reset_admin_password_public():
    if request.method == "POST":
        if request.form.get("confirmation", "").strip().upper() != "RESTABLECER ADMIN":
            flash("Escribe RESTABLECER ADMIN para confirmar la recuperación.", "error")
            return redirect(url_for("reset_admin_password_public"))
        with db() as connection:
            connection.execute("UPDATE teachers SET password=? WHERE is_admin=1", (generate_password_hash("admin123"),))
        flash("La clave de admin fue restaurada a: admin123. Inicia sesión como admin.", "success")
        return redirect(url_for("login"))
    return render_template("reset_admin_password.html")


@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/")
@teacher_required
def index():
    teacher_id = session.get("teacher_id")
    is_admin = teacher_is_admin(teacher_id)
    is_guide = is_guide_teacher(teacher_id)
    setup = None
    admin_snapshot = None
    group_summary = []
    teacher_summary = []
    with db() as connection:
        if is_admin:
            students = connection.execute("SELECT s.*, g.name AS group_name FROM students s LEFT JOIN groups g ON g.id=s.group_id WHERE s.teacher_id=? OR g.teacher_id=? ORDER BY s.name", (teacher_id, teacher_id)).fetchall()
            count = connection.execute("SELECT COUNT(*) AS n FROM partial_grades").fetchone()["n"]
            group_summary = connection.execute("""
                SELECT g.id,g.name,g.grade,g.section,g.academic_year,
                       COUNT(DISTINCT s.id) AS students,COUNT(DISTINCT c.id) AS classes
                FROM groups g LEFT JOIN students s ON s.group_id=g.id LEFT JOIN classes c ON c.group_id=g.id
                GROUP BY g.id ORDER BY g.grade,g.section,g.name
            """).fetchall()
            teacher_summary = connection.execute("""
                SELECT t.id,t.name,t.email,r.role,
                       COUNT(DISTINCT c.id) AS classes,
                       GROUP_CONCAT(DISTINCT s.name) AS subjects
                FROM teachers t
                JOIN teacher_roles r ON r.teacher_id=t.id AND r.role='teacher'
                LEFT JOIN classes c ON c.teacher_id=t.id
                LEFT JOIN subjects s ON s.id=c.subject_id
                WHERE t.id<>? GROUP BY t.id ORDER BY t.name
            """, (teacher_id,)).fetchall()
        elif is_guide:
            students = connection.execute("""
                SELECT DISTINCT s.*, g.name AS group_name
                FROM students s LEFT JOIN groups g ON g.id=s.group_id
                WHERE g.teacher_id=? OR (s.group_id IS NULL AND s.teacher_id=?) ORDER BY s.name
            """, (teacher_id, teacher_id)).fetchall()
            group_summary = connection.execute("""
                SELECT g.id,g.name,g.grade,g.section,g.academic_year,
                       COUNT(DISTINCT s.id) AS students,COUNT(DISTINCT c.id) AS classes
                FROM groups g
                LEFT JOIN students s ON s.group_id=g.id
                LEFT JOIN classes c ON c.group_id=g.id
                WHERE g.teacher_id=?
                GROUP BY g.id ORDER BY g.grade,g.section,g.name
            """, (teacher_id,)).fetchall()
            count = connection.execute("""
                SELECT COUNT(DISTINCT pg.id) AS n FROM partial_grades pg
                JOIN students s ON s.id=pg.student_id
                LEFT JOIN groups g ON g.id=s.group_id
                WHERE g.teacher_id=? OR (s.group_id IS NULL AND s.teacher_id=?)
            """, (teacher_id, teacher_id)).fetchone()["n"]
        else:
            students = connection.execute("""
                SELECT DISTINCT s.*, g.name AS group_name
                FROM students s
                LEFT JOIN groups g ON g.id=s.group_id
                LEFT JOIN student_classes sc ON sc.student_id=s.id
                LEFT JOIN classes c ON c.id=sc.class_id
                WHERE s.teacher_id=? OR c.teacher_id=?
                ORDER BY s.name
            """, (teacher_id, teacher_id)).fetchall()
            count = connection.execute("""
                SELECT COUNT(*) AS n
                FROM partial_grades pg
                JOIN students s ON s.id=pg.student_id
                LEFT JOIN student_classes sc ON sc.student_id=s.id
                LEFT JOIN classes c ON c.id=sc.class_id
                WHERE s.teacher_id=? OR c.teacher_id=?
            """, (teacher_id, teacher_id)).fetchone()["n"]
            group_summary = connection.execute("""
                SELECT g.id,g.name,g.grade,g.section,g.academic_year,
                       COUNT(DISTINCT s.id) AS students,COUNT(DISTINCT c.id) AS classes
                FROM groups g
                JOIN classes c ON c.group_id=g.id AND c.teacher_id=?
                LEFT JOIN students s ON s.group_id=g.id AND s.enrollment_status='active'
                GROUP BY g.id ORDER BY g.grade,g.section,g.name
            """, (teacher_id,)).fetchall()
    if is_admin:
        with db() as connection:
            admin_snapshot = {
                "students": connection.execute("SELECT COUNT(*) AS n FROM students WHERE enrollment_status='active'").fetchone()["n"],
                "groups": connection.execute("SELECT COUNT(*) AS n FROM groups").fetchone()["n"],
                "teachers": connection.execute("SELECT COUNT(*) AS n FROM teachers WHERE is_admin=0").fetchone()["n"],
                "classes": connection.execute("SELECT COUNT(*) AS n FROM classes").fetchone()["n"],
                "pending_notes": connection.execute("SELECT COUNT(*) AS n FROM partial_grades WHERE COALESCE(status,'En proceso') NOT IN ('Entregado','Cerrado')").fetchone()["n"],
            }
            checks = [
                ("Crear usuarios", "Director y docentes", connection.execute("SELECT COUNT(*) AS n FROM teachers WHERE is_admin=0").fetchone()["n"] > 0, "teachers_view"),
                ("Crear materias", "Catálogo de asignaturas", connection.execute("SELECT COUNT(*) AS n FROM subject_catalog WHERE active=1").fetchone()["n"] > 0, "subject_catalog"),
                ("Registrar estudiantes", "Matrículas activas", connection.execute("SELECT COUNT(*) AS n FROM students WHERE enrollment_status='active'").fetchone()["n"] > 0, "students"),
            ]
        setup = {"level": setup_level(), "pending": [{"step": i + 1, "label": label, "detail": detail, "done": done, "url": url_for(target)} for i, (label, detail, done, target) in enumerate(checks)]}
    summaries = [(student, summary(student)[1]) for student in students]
    values = [final for _, final in summaries if final is not None]
    if teacher_is_secretary(teacher_id):
        with db() as connection:
            students = connection.execute("""
                SELECT s.*, g.name AS group_name
                FROM students s LEFT JOIN groups g ON g.id=s.group_id
                ORDER BY g.name, s.name
            """).fetchall()
            count = connection.execute("SELECT COUNT(*) AS n FROM partial_grades").fetchone()["n"]
        summaries = [(student, summary(student)[1]) for student in students]
        values = [final for _, final in summaries if final is not None]
    dashboard_stats = {"labels": ["Excelencia", "Aprobado", "Extraordinaria", "No promovido"], "counts": [0, 0, 0, 0], "partial_averages": [0, 0, 0, 0], "students": [], "subject_averages": []}
    with db() as connection:
        visible_ids = [student["id"] for student in students]
        if visible_ids:
            placeholders = ",".join("?" * len(visible_ids))
            grade_rows = connection.execute(f"SELECT pg.student_id,pg.subject_id,pg.partial,pg.work1,pg.work2,pg.work3,pg.work4,pg.work5,pg.work6,pg.exam,s.name AS subject_name FROM partial_grades pg JOIN subjects s ON s.id=pg.subject_id WHERE pg.student_id IN ({placeholders}) ORDER BY pg.student_id,pg.subject_id,pg.partial", visible_ids).fetchall()
            by_student = {}
            by_partial = {p: [] for p in range(1, 5)}
            by_subject = {}
            for row in grade_rows:
                score = round(sum(float(row[f"work{i}"] or 0) for i in range(1, 7)) + float(row["exam"] or 0), 2)
                by_student.setdefault(row["student_id"], {}).setdefault(row["subject_id"], []).append(score)
                by_partial[row["partial"]].append(score)
                by_subject.setdefault(row["subject_name"], []).append(score)
            formative_tokens = ("conducta", "creciendo en valores", "educacion fisica", "talleres de arte", "dignidad")
            for student in students:
                subject_scores = []
                failed = 0
                student_partial_values = {p: [] for p in range(1, 5)}
                for subject_id, scores in by_student.get(student["id"], {}).items():
                    subject_name = next((r["subject_name"] for r in grade_rows if r["student_id"] == student["id"] and r["subject_id"] == subject_id), "")
                    average = sum(scores) / len(scores)
                    for partial_index, partial_score in enumerate(scores, 1):
                        student_partial_values[partial_index].append(partial_score)
                    if not any(token in subject_name.casefold().replace("á", "a").replace("é", "e").replace("í", "i").replace("ó", "o").replace("ú", "u") for token in formative_tokens):
                        subject_scores.append(average)
                        failed += int(average < 60)
                general = sum(subject_scores) / len(subject_scores) if subject_scores else 0
                category = 0 if failed == 0 and general >= 90 else 1 if failed == 0 else 2 if failed <= 2 else 3
                dashboard_stats["counts"][category] += 1
                dashboard_stats["students"].append({"id": student["id"], "name": student["name"], "code": student["code"] or "—", "category": dashboard_stats["labels"][category], "average": round(general), "failed": failed, "partial_averages": [round(sum(student_partial_values[p]) / len(student_partial_values[p])) if student_partial_values[p] else 0 for p in range(1, 5)], "subjects": [{"name": next((r["subject_name"] for r in grade_rows if r["student_id"] == student["id"] and r["subject_id"] == sid), "Materia"), "partials": [round(score) for score in scores], "average": round(sum(scores) / len(scores))} for sid, scores in by_student.get(student["id"], {}).items()]})
            dashboard_stats["partial_averages"] = [round(sum(values) / len(values), 2) if values else 0 for values in by_partial.values()]
            dashboard_stats["subject_averages"] = [{"name": name, "average": round(sum(values) / len(values), 2)} for name, values in sorted(by_subject.items())]
    return render_template("dashboard.html", students=students, summaries=summaries,
                           average=round(sum(values) / len(values), 2) if values else 0, grade_count=count,
                           is_guide=is_guide, setup=setup, group_summary=group_summary,
                           teacher_summary=teacher_summary, is_admin=teacher_is_admin(teacher_id),
                           is_secretary=teacher_is_secretary(teacher_id), admin_snapshot=admin_snapshot, dashboard_stats=dashboard_stats)


@app.post("/dashboard-report.pdf")
@teacher_required
def dashboard_report_pdf():
    teacher_id = session.get("teacher_id")
    requested = request.form.get("report_type", "all")
    requested_period = request.form.get("period", "annual")
    classes, students = grade_sheet_data(teacher_id)
    formative_tokens = ("conducta", "creciendo en valores", "educacion fisica", "talleres de arte", "dignidad")
    rows = []
    for item in students:
        academic = []
        for cls in classes:
            scores = item["grades"].get(cls["id"], {})
            values = [float(scores[p]) for p in range(1, 5) if scores.get(p) is not None]
            if values:
                name = cls["subject_name"]
                if not any(token in name.casefold().replace("á", "a").replace("é", "e").replace("í", "i").replace("ó", "o").replace("ú", "u") for token in formative_tokens):
                    academic.append((name, sum(values) / len(values)))
        failed = [(name, score) for name, score in academic if score < 60]
        if requested_period in {"1", "2", "3", "4"}:
            partial_number = int(requested_period)
            period_scores = []
            for cls in classes:
                scores = item["grades"].get(cls["id"], {})
                if scores.get(partial_number) is not None and not any(token in cls["subject_name"].casefold().replace("á", "a").replace("é", "e").replace("í", "i").replace("ó", "o").replace("ú", "u") for token in formative_tokens):
                    period_scores.append(float(scores[partial_number]))
            average = sum(period_scores) / len(period_scores) if period_scores else 0
        else:
            average = sum(score for _, score in academic) / len(academic) if academic else 0
        category = "Excelencia" if not failed and average >= 90 else "Aprobado" if not failed else "Extraordinaria" if len(failed) <= 2 else "No promovido"
        rows.append({"student": item["student"], "average": average, "failed": failed, "category": category})
    filters = {"all": "Todos los estudiantes", "Excelencia": "Excelencias académicas", "Aprobado": "Estudiantes aprobados", "Extraordinaria": "Con derecho a extraordinaria", "No promovido": "Sin derecho / no promovidos"}
    if requested not in filters: requested = "all"
    selected = rows if requested == "all" else [row for row in rows if row["category"] == requested]
    counts = {label: sum(row["category"] == label for row in rows) for label in ("Excelencia", "Aprobado", "Extraordinaria", "No promovido")}
    current = settings(teacher_id)
    with db() as connection:
        academic_years = [str(row["academic_year"]) for row in connection.execute("SELECT DISTINCT g.academic_year FROM groups g JOIN students s ON s.group_id=g.id WHERE g.academic_year IS NOT NULL AND s.enrollment_status='active' ORDER BY g.academic_year").fetchall()]
    year_label = ", ".join(academic_years) if academic_years else "No registrado"
    output = io.BytesIO(); document = SimpleDocTemplate(output, pagesize=landscape(legal), rightMargin=28, leftMargin=28, topMargin=28, bottomMargin=78)
    styles = getSampleStyleSheet(); small = ParagraphStyle("dashboard_report_small", parent=styles["Normal"], fontSize=8, leading=10)
    title = ParagraphStyle("dashboard_report_title", parent=styles["Title"], alignment=TA_CENTER, fontName=PDF_FONT_BOLD, fontSize=16)
    period_label = {"annual": "Promedio anual", "1": "Parcial I", "2": "Parcial II", "3": "Parcial III", "4": "Parcial IV"}.get(requested_period, "Promedio anual")
    story = [Paragraph(escape(current.get("school_name") or "Centro educativo"), title), Paragraph("REPORTE DE SITUACIÓN ACADÉMICA", title), Spacer(1, 8), Paragraph(escape(f"Año lectivo: {year_label}"), small), Paragraph(escape(filters[requested] + " · " + period_label), styles["Heading2"]), Paragraph(escape("Resumen: " + " · ".join(f"{key}: {value}" for key, value in counts.items())), small), Spacer(1, 10)]
    with db() as connection:
        group_names = {row["id"]: row["name"] for row in connection.execute("SELECT id,name FROM groups").fetchall()}
        teacher_row = connection.execute("SELECT name FROM teachers WHERE id=?", (teacher_id,)).fetchone()
    guide_name = teacher_row["name"] if teacher_row else current.get("teacher_name") or "Docente guía"
    data = [["No.", "Estudiante", "Código", "Grupo", "Promedio general", "Materias aplazadas", "Situación"]]
    for index, row in enumerate(sorted(selected, key=lambda value: value["student"]["name"].casefold()), 1):
        student = row["student"]; failed_text = Paragraph(escape("; ".join(f"{name}: {score:.0f}" for name, score in row["failed"]) or "Ninguna"), small)
        group_name = student["group_name"] if "group_name" in student.keys() else group_names.get(student["group_id"], "—") if "group_id" in student.keys() else "—"
        data.append([str(index), Paragraph(escape(student["name"]), small), student["code"] or "—", group_name or "—", f"{row['average']:.0f}", failed_text, Paragraph(escape(row["category"]), small)])
    table = Table(data, colWidths=[.4*inch, 2.2*inch, 1.2*inch, 1.5*inch, 1.2*inch, 3.5*inch, 1.8*inch], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), "#1769a8"), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("FONTNAME", (0, 0), (-1, 0), PDF_FONT_BOLD), ("GRID", (0, 0), (-1, -1), .4, colors.grey), ("FONTSIZE", (0, 0), (-1, -1), 8), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("ALIGN", (0, 0), (-1, -1), "CENTER")]))
    story.append(table); story.append(Spacer(1, 10)); story.append(Paragraph("Criterio aplicado: promedio anual por materia; Conducta y componentes formativos no cuentan como materias aplazadas. Una o dos materias académicas permiten evaluación extraordinaria; más de dos corresponden a no promoción, conforme a la normativa aplicable y a la configuración del centro.", small))
    def report_footer(canvas, doc):
        canvas.saveState(); width, _ = landscape(legal); y = 32
        draw_standard_pdf_header(canvas, doc, current.get("school_name") or "Centro educativo", year_label)
        canvas.setStrokeColor(colors.HexColor("#9aa8b6")); canvas.setLineWidth(.6)
        block_width = 510
        block_start = (width - block_width) / 2
        first_center = block_start + 85
        second_center = block_start + 255
        third_center = block_start + 425
        canvas.line(block_start, y, block_start + 170, y); canvas.setFont("Helvetica", 7); canvas.drawCentredString(first_center, y - 10, "SELLO DE DIRECCIÓN")
        canvas.line(block_start + 170, y, block_start + 340, y); canvas.drawCentredString(second_center, y - 10, f"Firma docente guía: {guide_name}")
        canvas.line(block_start + 340, y, block_start + 510, y); canvas.drawCentredString(third_center, y - 10, "Firma de Dirección")
        canvas.restoreState()
    document.build(story, onFirstPage=report_footer, onLaterPages=report_footer); output.seek(0)
    return send_file(output, mimetype="application/pdf", as_attachment=True, download_name="reporte-situacion-academica.pdf")


@app.route("/groups", methods=["GET", "POST"])
@teacher_required
@workflow_required(0, 1, 2, 3)
def groups():
    teacher_id = session.get("teacher_id")
    if not (is_guide_teacher(teacher_id) or teacher_is_admin(teacher_id)):
        flash("Solo el administrador o el docente guía pueden consultar estos grupos.", "error")
        return redirect(url_for("index"))
    if request.method == "POST":
        if not is_guide_teacher(teacher_id) and not teacher_is_admin(teacher_id):
            flash("Solo el administrador o el docente guía pueden gestionar esta información.", "error")
            return redirect(url_for("groups"))
        if request.form.get("action") == "update_community":
            group_id = request.form.get("group_id", type=int)
            whatsapp_link = request.form.get("whatsapp_link", "").strip()
            classroom_link = request.form.get("classroom_link", "").strip()
            teacher_contact_phone = request.form.get("teacher_contact_phone", "").strip()
            teacher_contact_email = request.form.get("teacher_contact_email", "").strip()
            with db() as connection:
                group = connection.execute("SELECT teacher_id,whatsapp_qr,classroom_qr FROM groups WHERE id=?", (group_id,)).fetchone()
                if not group or (not teacher_is_admin(teacher_id) and group["teacher_id"] != teacher_id):
                    flash("No tienes permiso para actualizar este grupo.", "error")
                    return redirect(url_for("groups"))
                qr_values = {}
                for field, old_value in (("whatsapp_qr", group["whatsapp_qr"]), ("classroom_qr", group["classroom_qr"])):
                    uploaded = request.files.get(field)
                    if uploaded and uploaded.filename:
                        filename = secure_filename(f"grupo-{group_id}-{field}-{uploaded.filename}")
                        os.makedirs(UPLOAD_DIR, exist_ok=True)
                        uploaded.save(os.path.join(UPLOAD_DIR, filename))
                        qr_values[field] = filename
                    else:
                        qr_values[field] = old_value or ""
                connection.execute("UPDATE groups SET whatsapp_link=?,whatsapp_qr=?,classroom_link=?,classroom_qr=?,teacher_contact_phone=?,teacher_contact_email=? WHERE id=?", (whatsapp_link, qr_values["whatsapp_qr"], classroom_link, qr_values["classroom_qr"], teacher_contact_phone, teacher_contact_email, group_id))
            flash("Datos de comunidad del grupo actualizados.", "success")
            return redirect(url_for("groups"))
        if request.form.get("action") == "update_context":
            if not teacher_is_admin(teacher_id):
                flash("Solo el director puede organizar los grupos.", "error")
                return redirect(url_for("groups"))
            group_id = request.form.get("group_id", type=int)
            grade = request.form.get("grade", "").strip()
            section = request.form.get("section", "").strip().upper()
            birth_date = request.form.get("birth_date", "").strip()
            gender = request.form.get("gender", "").strip() if request.form.get("gender", "").strip() in ("Femenino", "Masculino") else ""
            academic_situation = request.form.get("academic_situation", "Regular").strip() if request.form.get("academic_situation", "Regular").strip() in ("Regular", "Repitente") else "Regular"
            academic_year = request.form.get("academic_year", type=int)
            with db() as connection:
                connection.execute("UPDATE groups SET grade=?,section=?,academic_year=? WHERE id=?", (grade, section, academic_year, group_id))
            flash("Datos académicos del grupo actualizados.", "success")
            return redirect(url_for("groups"))
        action = request.form.get("action")
        if action in ("add_student", "update_student"):
            if action == "add_student":
                flash("La matrícula se realiza desde el módulo Matrícula.", "error")
                return redirect(url_for("enrollment"))
            group_id = request.form.get("group_id", type=int)
            code = request.form.get("code", "").strip()
            name = request.form.get("student_name", "").strip()
            section = request.form.get("section", "").strip().upper()
            class_ids = [int(value) for value in request.form.getlist("class_id") if value.isdigit()]
            student_id = request.form.get("student_id", type=int)
            profile_fields = {key: request.form.get(key, "").strip() for key in ("birth_date", "gender", "academic_situation", "guardian_name", "guardian_relationship", "guardian_phone", "health_notes", "special_needs", "allergies", "authorized_medications", "authorized_pickup", "administrative_notes", "inclusion_condition", "inclusion_needs", "inclusion_communication", "inclusion_sensory", "inclusion_strategies", "inclusion_adjustments", "inclusion_followup")}
            if not group_id or not code or not name or (action == "update_student" and not student_id):
                flash("Grupo, código y nombre del estudiante son obligatorios.", "error")
                return redirect(url_for("groups"))
            try:
                sync_approved_subjects()
                default_class_ids = ensure_group_subject_classes(group_id)
                if not class_ids:
                    class_ids = default_class_ids
                with db() as connection:
                    valid_group = connection.execute(
                        "SELECT 1 FROM groups WHERE id=? AND teacher_id=?",
                        (group_id, teacher_id),
                    ).fetchone()
                    if not valid_group:
                        flash("El grupo no existe o no pertenece al docente guía.", "error")
                        return redirect(url_for("groups"))
                    duplicate_code = connection.execute(
                        """
                        SELECT 1 FROM students
                        WHERE code=? COLLATE NOCASE AND (? IS NULL OR id<>?)
                        """,
                        (code, student_id, student_id),
                    ).fetchone()
                    if duplicate_code:
                        flash("Ese código ya está registrado. Cada estudiante debe tener un código único.", "error")
                        return redirect(url_for("groups"))
                    if class_ids:
                        group = connection.execute(
                            "SELECT grade, section, academic_year FROM groups WHERE id=?",
                            (group_id,),
                        ).fetchone()
                        if not group:
                            flash("El grupo no existe o no pertenece al docente guía.", "error")
                            return redirect(url_for("groups"))
                        placeholders = ",".join("?" for _ in class_ids)
                        valid_classes = connection.execute(
                            f"""
                            SELECT COUNT(DISTINCT c.id) AS n
                            FROM classes c
                            JOIN teacher_roles tr ON tr.teacher_id=c.teacher_id AND tr.role IN ('teacher','guide')
                            WHERE c.id IN ({placeholders})
                              AND (
                                  c.group_id=?
                                  OR (
                                      c.year=?
                                      AND c.grade=?
                                      AND (? = '' OR c.section=? OR c.section IS NULL)
                                  )
                              )
                            """,
                            (*class_ids, group_id, group["academic_year"], group["grade"] or "", group["section"] or "", group["section"] or ""),
                        ).fetchone()["n"]
                        if valid_classes != len(set(class_ids)):
                            flash("Una o más materias no pertenecen al grupo ni a su nivel académico o docente asignado.", "error")
                            return redirect(url_for("groups"))
                    if action == "update_student":
                        belongs_to_group = connection.execute(
                            "SELECT 1 FROM students WHERE id=? AND group_id=? AND enrollment_status='active'",
                            (student_id, group_id),
                        ).fetchone()
                        if not belongs_to_group:
                            flash("El estudiante no pertenece a este grupo.", "error")
                            return redirect(url_for("groups"))
                        if "inclusion_condition" not in request.form:
                            current = connection.execute("SELECT guardian_name,guardian_relationship,guardian_phone,health_notes,special_needs,allergies,authorized_medications,authorized_pickup,administrative_notes,inclusion_condition,inclusion_needs,inclusion_communication,inclusion_sensory,inclusion_strategies,inclusion_adjustments,inclusion_followup FROM students WHERE id=?", (student_id,)).fetchone()
                            for key in profile_fields:
                                if key in current.keys(): profile_fields[key] = current[key] or ""
                        connection.execute(
                            "UPDATE students SET code=?,name=?,section=?,birth_date=?,gender=?,academic_situation=?,guardian_name=?,guardian_relationship=?,guardian_phone=?,health_notes=?,special_needs=?,allergies=?,authorized_medications=?,authorized_pickup=?,administrative_notes=?,inclusion_condition=?,inclusion_needs=?,inclusion_communication=?,inclusion_sensory=?,inclusion_strategies=?,inclusion_adjustments=?,inclusion_followup=? WHERE id=?",
                            (code, name, section, profile_fields["birth_date"], profile_fields["gender"], profile_fields["academic_situation"], profile_fields["guardian_name"], profile_fields["guardian_relationship"], profile_fields["guardian_phone"], profile_fields["health_notes"], profile_fields["special_needs"], profile_fields["allergies"], profile_fields["authorized_medications"], profile_fields["authorized_pickup"], profile_fields["administrative_notes"], profile_fields["inclusion_condition"], profile_fields["inclusion_needs"], profile_fields["inclusion_communication"], profile_fields["inclusion_sensory"], profile_fields["inclusion_strategies"], profile_fields["inclusion_adjustments"], profile_fields["inclusion_followup"], student_id),
                        )
                        connection.execute(
                            "DELETE FROM student_classes WHERE student_id=?",
                            (student_id,),
                        )
                    else:
                        connection.execute(
                            "INSERT INTO students(code,name,section,birth_date,gender,academic_situation,group_id,teacher_id) VALUES(?,?,?,?,?,?,?,?)",
                            (code, name, section, birth_date, gender, academic_situation, group_id, teacher_id),
                        )
                        student_id = connection.execute(
                            "SELECT last_insert_rowid() AS id",
                        ).fetchone()["id"]
                    for class_id in class_ids:
                        connection.execute("""
                            INSERT OR IGNORE INTO student_classes(student_id,class_id)
                            SELECT ?,c.id FROM classes c
                            JOIN teachers t ON t.id=c.teacher_id
                            JOIN teacher_roles tr ON tr.teacher_id=t.id AND tr.role IN ('teacher','guide')
                            WHERE c.id=? AND c.group_id=?
                        """, (student_id, class_id, group_id))
                if action == "update_student":
                    flash("Matrícula actualizada correctamente.", "success")
                else:
                    flash("Matrícula confirmada. El código del estudiante es único.", "success")
            except sqlite3.IntegrityError:
                flash("Ese código ya está registrado. Cada estudiante debe tener un código único.", "error")
            return redirect(url_for("groups"))
        if setup_level() not in (1, 2, 3, 4):
            flash("La creación de grupos solo está disponible en la etapa de grupos y materias.", "error")
            return redirect(url_for("groups"))
        # Admin may create groups for any guide; a guide may create one for
        # their own matrícula workspace.
        name = request.form.get("name", "").strip()
        first_name = request.form.get("first_name", "").strip()
        last_name = request.form.get("last_name", "").strip()
        hire_date = request.form.get("hire_date", "").strip()
        employment_status = request.form.get("employment_status", "Activo").strip() or "Activo"
        status_start_date = request.form.get("status_start_date", hire_date).strip()
        status_end_date = request.form.get("status_end_date", "").strip()
        reentry_date = request.form.get("reentry_date", "").strip()
        employment_reason = request.form.get("employment_reason", "").strip()
        grade = request.form.get("grade", "").strip()
        section = request.form.get("section", "").strip().upper()
        academic_year = request.form.get("academic_year", type=int)
        guide_id = request.form.get("guide_id", type=int)
        if is_guide_teacher(teacher_id):
            guide_id = teacher_id
        if not name:
            flash("Escribe un nombre para el grupo.", "error")
        else:
            try:
                with db() as connection:
                    guide = connection.execute("SELECT id FROM teachers t JOIN teacher_roles r ON r.teacher_id=t.id WHERE t.id=? AND t.is_admin=0 AND r.role='guide'", (guide_id,)).fetchone() if guide_id else None
                    if guide_id and not guide:
                        flash("El docente guía seleccionado no es válido.", "error")
                        return redirect(url_for("groups"))
                    connection.execute("INSERT INTO groups(name,grade,section,academic_year,teacher_id) VALUES(?,?,?,?,?)", (name, grade, section, academic_year, guide_id))
                    new_group_id = connection.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
                sync_approved_subjects()
                ensure_group_subject_classes(new_group_id)
                flash("Grupo creado correctamente.", "success")
            except sqlite3.IntegrityError:
                flash("Ese grupo ya existe.", "error")
            except sqlite3.Error as error:
                flash(f"No se pudo crear el grupo: {error}", "error")
        return redirect(url_for("groups"))
    sync_approved_subjects()
    with db() as connection:
        if teacher_is_admin(teacher_id):
            group_rows = connection.execute("SELECT g.*, COUNT(s.id) AS student_count FROM groups g LEFT JOIN students s ON s.group_id=g.id AND s.enrollment_status='active' GROUP BY g.id ORDER BY g.name").fetchall()
        else:
            group_rows = connection.execute("SELECT g.*, COUNT(s.id) AS student_count FROM groups g LEFT JOIN students s ON s.group_id=g.id AND s.enrollment_status='active' WHERE g.teacher_id=? GROUP BY g.id ORDER BY g.name", (teacher_id,)).fetchall()
        for group in group_rows:
            ensure_group_subject_classes(group["id"])
        group_data = []
        for group in group_rows:
            classes = group_enrollment_class_options(group["id"])
            students = connection.execute("""
                SELECT s.*,
                       GROUP_CONCAT(DISTINCT sc.class_id) AS enrolled_class_ids,
                       COALESCE(pg.grade_records,0) AS grade_records,
                       COALESCE(pg.pending_grade_records,0) AS pending_grade_records
                FROM students s
                LEFT JOIN student_classes sc ON sc.student_id=s.id
                LEFT JOIN (
                    SELECT student_id,COUNT(*) AS grade_records,
                           SUM(CASE WHEN COALESCE(status,'En proceso') NOT IN ('Entregado','Cerrado')
                                    THEN 1 ELSE 0 END) AS pending_grade_records
                    FROM partial_grades GROUP BY student_id
                ) pg ON pg.student_id=s.id
                WHERE s.group_id=? AND s.enrollment_status='active'
                GROUP BY s.id ORDER BY s.name
            """, (group["id"],)).fetchall()
            group_data.append({"group": group, "classes": classes, "students": students})
        subjects = connection.execute("""
            SELECT s.id,s.name,s.grade,s.year FROM subjects s
            WHERE NOT EXISTS (
                SELECT 1 FROM subject_catalog sc
                WHERE sc.active=0 AND sc.name=s.name COLLATE NOCASE
            )
            ORDER BY s.name,s.grade
        """).fetchall()
        teachers = connection.execute("""
            SELECT t.id,t.name,t.grade FROM teachers t
            JOIN teacher_roles tr ON tr.teacher_id=t.id AND tr.role IN ('teacher','guide')
            ORDER BY t.name
        """).fetchall()
        guides = connection.execute("""
            SELECT t.id,t.name FROM teachers t JOIN teacher_roles r ON r.teacher_id=t.id
            WHERE t.is_admin=0 AND r.role='guide' ORDER BY t.name
        """).fetchall()
    return render_template("groups.html", groups=group_data, subjects=subjects, teachers=teachers, guides=guides, workflow_level=setup_level(), can_manage=is_guide_teacher(teacher_id), is_admin=teacher_is_admin(teacher_id), read_only=teacher_is_admin(teacher_id))


@app.post("/groups/<int:group_id>/delete")
@admin_required
def delete_group(group_id):
    with db() as connection:
        teacher_id = session.get("teacher_id")
        count = connection.execute("SELECT COUNT(*) AS n FROM students WHERE group_id=?", (group_id,)).fetchone()["n"]
        classes = connection.execute("SELECT COUNT(*) AS n FROM classes WHERE group_id=?", (group_id,)).fetchone()["n"]
        if count or classes:
            flash("No se puede eliminar un grupo con estudiantes o materias asignadas.", "error")
        else:
            create_database_backup("antes-de-eliminar-grupo")
            connection.execute("DELETE FROM groups WHERE id=? AND teacher_id=?", (group_id, teacher_id))
            flash("Grupo eliminado.", "success")
    return redirect(url_for("groups"))


@app.route("/subjects", methods=["GET", "POST"])
@director_or_admin_required
@workflow_required(1)
def subjects_view():
    if teacher_is_admin(session.get('teacher_id')):
        return redirect(url_for('subject_catalog'))
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        grade = request.form.get("grade", "").strip()
        year = request.form.get("year", type=int)
        if not name:
            flash("El nombre de la materia no puede estar vacío.", "error")
        else:
            with db() as connection:
                try:
                    connection.execute("INSERT INTO subjects(name,grade,year,created_by) VALUES(?,?,?,?)", (name, grade, year, session.get("teacher_id")))
                    flash("Materia creada correctamente.", "success")
                except sqlite3.IntegrityError:
                    flash("No se pudo crear la materia.", "error")
        return redirect(url_for("subjects_view"))
    with db() as connection:
        rows = connection.execute("SELECT s.*, t.name AS created_by_name FROM subjects s LEFT JOIN teachers t ON t.id=s.created_by ORDER BY s.name, s.grade, s.year").fetchall()
    return render_template("subjects.html", subjects=rows)


@app.route("/classes", methods=["GET", "POST"])
@director_or_admin_required
@workflow_required(2, 3)
def classes_view():
    teacher_id = session.get("teacher_id")
    if teacher_is_admin(teacher_id):
        sync_approved_subjects()
    available_subject_ids = {subject["id"] for subject in get_teacher_subjects(teacher_id)}
    with db() as connection:
        subjects = get_teacher_subjects(teacher_id)
        if teacher_is_admin(teacher_id) or get_teacher_role(teacher_id) == "guide":
            classes = connection.execute("SELECT c.*, s.name AS subject_name, t.name AS teacher_name, g.name AS group_name FROM classes c LEFT JOIN subjects s ON s.id=c.subject_id LEFT JOIN teachers t ON t.id=c.teacher_id LEFT JOIN groups g ON g.id=c.group_id ORDER BY g.name,c.name").fetchall()
        else:
            classes = connection.execute("SELECT c.*, s.name AS subject_name FROM classes c LEFT JOIN subjects s ON s.id=c.subject_id WHERE c.teacher_id=? ORDER BY c.name", (teacher_id,)).fetchall()
    subjects = sorted(subjects, key=lambda row: mined_subject_order(row["name"]))
    classes = sorted(classes, key=lambda row: (row["group_name"] or "", mined_subject_order(row["subject_name"] or row["name"])))
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        subject_id = request.form.get("subject_id", type=int)
        assigned_teacher_id = request.form.get("teacher_id", type=int)
        group_id = request.form.get("group_id", type=int)
        grade = request.form.get("grade", "").strip()
        year = request.form.get("year", type=int)
        if not name or not subject_id or not assigned_teacher_id or not group_id:
            flash("Grupo, nombre, materia y docente son obligatorios para la clase.", "error")
            return redirect(url_for("classes_view"))
        if subject_id not in available_subject_ids:
            flash("La materia no está aprobada o disponible para crear clases.", "error")
            return redirect(url_for("classes_view"))
        with db() as connection:
            try:
                valid = connection.execute("""
                    SELECT t.id,t.name,t.grade,t.section,tr.role,
                           EXISTS(SELECT 1 FROM assignments a WHERE a.teacher_id=t.id) AS has_assignments,
                           EXISTS(SELECT 1 FROM assignments a WHERE a.teacher_id=t.id AND a.subject_id=?) AS subject_assigned
                    FROM teachers t
                    JOIN teacher_roles tr ON tr.teacher_id=t.id AND tr.role IN ('teacher','guide')
                    WHERE t.id=?
                """, (subject_id, assigned_teacher_id)).fetchone()
                if not valid:
                    flash("El docente seleccionado no existe.", "error")
                    return redirect(url_for("classes_view"))
                if valid["role"] == "guide" and valid["has_assignments"] and not valid["subject_assigned"]:
                    flash(f"{valid['name']} no tiene asignada la materia seleccionada.", "error")
                    return redirect(url_for("classes_view"))
                valid_group = connection.execute("SELECT 1 FROM groups WHERE id=?", (group_id,)).fetchone()
                if not valid_group:
                    flash("El grupo seleccionado no existe.", "error")
                    return redirect(url_for("classes_view"))
                group_context = connection.execute("SELECT grade,section,academic_year,name FROM groups WHERE id=?", (group_id,)).fetchone()
                allowed_grades = {item.strip().lower() for item in (valid["grade"] or "").split(",") if item.strip()}
                group_grade = (group_context["grade"] or "").strip().lower() if group_context else ""
                if group_grade and allowed_grades and group_grade not in allowed_grades:
                    flash(f"{valid['name']} no está autorizado para impartir {group_context['grade']}.", "error")
                    return redirect(url_for("classes_view"))
                allowed_sections = {item.strip().upper() for item in (valid["section"] or "").split(",") if item.strip()}
                group_section = (group_context["section"] or "").strip().upper() if group_context else ""
                if group_section and allowed_sections and "LIBRE" not in allowed_sections and group_section not in allowed_sections:
                    flash(f"{valid['name']} no está autorizado para la sección {group_context['section']}.", "error")
                    return redirect(url_for("classes_view"))
                subject_context = connection.execute("SELECT grade,year FROM subjects WHERE id=?", (subject_id,)).fetchone()
                grade = (subject_context["grade"] if subject_context and subject_context["grade"] else group_context["grade"] or group_context["name"]) if group_context else grade
                year = (subject_context["year"] if subject_context and subject_context["year"] else group_context["academic_year"]) if group_context else year
                section = group_context["section"] if group_context else ""
                connection.execute("INSERT INTO classes(name,subject_id,grade,year,section,group_id,teacher_id) VALUES(?,?,?,?,?,?,?)", (name, subject_id, grade, year, section, group_id, assigned_teacher_id))
                flash("Clase creada correctamente.", "success")
            except sqlite3.IntegrityError:
                flash("No se pudo crear la clase.", "error")
        return redirect(url_for("classes_view"))
    with db() as connection:
        teachers = connection.execute("""
            SELECT t.id,t.name FROM teachers t
            JOIN teacher_roles tr ON tr.teacher_id=t.id
            WHERE tr.role='teacher' OR (
                tr.role='guide' AND EXISTS (
                    SELECT 1 FROM assignments a WHERE a.teacher_id=t.id
                )
            )
            ORDER BY t.name
        """).fetchall()
        groups_for_class = connection.execute("SELECT id,name FROM groups ORDER BY name").fetchall()
    return render_template("classes.html", classes=classes, subjects=subjects, teachers=teachers, groups=groups_for_class)


@app.post("/classes/<int:class_id>/delete")
@admin_required
def delete_class(class_id):
    teacher_id = session.get("teacher_id")
    if not teacher_can_access_class(class_id, teacher_id):
        flash("No puedes eliminar esta clase.", "error")
        return redirect(url_for("classes_view"))
    create_database_backup("antes-de-eliminar-clase")
    with db() as connection:
        connection.execute("DELETE FROM classes WHERE id=?", (class_id,))
    flash("Clase eliminada.", "success")
    return redirect(url_for("classes_view"))


@app.route("/assignments", methods=["GET", "POST"])
@director_or_admin_required
def assignments_view():
    if request.method == "POST":
        teacher_id = request.form.get("teacher_id", type=int)
        subject_ids = list(dict.fromkeys(
            int(value) for value in request.form.getlist("subject_id") if value.isdigit()
        ))
        if not teacher_id:
            flash("Selecciona un docente guía.", "error")
            return redirect(url_for("assignments_view"))
        with db() as connection:
            guide = connection.execute("""
                SELECT 1 FROM teachers t JOIN teacher_roles r ON r.teacher_id=t.id
                WHERE t.id=? AND t.is_admin=0 AND r.role='guide'
            """, (teacher_id,)).fetchone()
            if not guide:
                flash("Solo se pueden asignar materias a docentes guía.", "error")
                return redirect(url_for("assignments_view"))
            if subject_ids:
                placeholders = ",".join("?" for _ in subject_ids)
                valid_ids = {
                    row["id"] for row in connection.execute(f"""
                        SELECT s.id FROM subjects s
                        JOIN subject_catalog sc ON sc.name=s.name COLLATE NOCASE AND sc.active=1
                        WHERE s.id IN ({placeholders})
                    """, subject_ids).fetchall()
                }
                if valid_ids != set(subject_ids):
                    flash("La selección contiene materias inactivas o inválidas.", "error")
                    return redirect(url_for("assignments_view"))
            connection.execute("DELETE FROM assignments WHERE teacher_id=?", (teacher_id,))
            connection.executemany(
                "INSERT INTO assignments(teacher_id,subject_id) VALUES(?,?)",
                [(teacher_id, subject_id) for subject_id in subject_ids],
            )
        flash("Materias asignadas al docente guía.", "success")
        return redirect(url_for("assignments_view"))
    with db() as connection:
        assignments = connection.execute("SELECT a.teacher_id, a.subject_id, t.name AS teacher_name, s.name AS subject_name FROM assignments a JOIN teachers t ON t.id=a.teacher_id JOIN subjects s ON s.id=a.subject_id ORDER BY t.name, s.name").fetchall()
        teachers = connection.execute("""
            SELECT t.* FROM teachers t
            JOIN teacher_roles tr ON tr.teacher_id=t.id AND tr.role='guide'
            ORDER BY t.name
        """).fetchall()
        teacher_assignments = {}
        for row in connection.execute(
            "SELECT teacher_id,subject_id FROM assignments ORDER BY teacher_id,subject_id",
        ).fetchall():
            teacher_assignments.setdefault(str(row["teacher_id"]), []).append(row["subject_id"])
        subjects = connection.execute("""
            SELECT s.* FROM subjects s
            JOIN subject_catalog sc ON sc.name=s.name COLLATE NOCASE AND sc.active=1
            ORDER BY s.name
        """).fetchall()
    return render_template("assignments.html", assignments=assignments, teachers=teachers, subjects=subjects, teacher_assignments=teacher_assignments)


@app.post("/assignments/<int:teacher_id>/<int:subject_id>/delete")
@director_or_admin_required
def delete_assignment(teacher_id, subject_id):
    with db() as connection:
        connection.execute("DELETE FROM assignments WHERE teacher_id=? AND subject_id=?", (teacher_id, subject_id))
    flash("Materia desasignada. Si el docente guía aún tiene otras materias asignadas, no podrá registrar notas en esta.", "success")
    return redirect(url_for("assignments_view"))


@app.route("/exams", methods=["GET", "POST"])
@teacher_required
def exams_view():
    return "El módulo de exámenes está deshabilitado.", 404
    teacher_id = session.get("teacher_id")
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        if not title:
            flash("Escribe un título para el examen.", "error")
            return redirect(url_for("exams_view"))
        questions = []
        for index in range(1, 5):
            exercises = [x.strip() for x in request.form.getlist(f"question_{index}") if x.strip()]
            text = exercises[0] if exercises else ""
            use_subpoints = bool(request.form.get(f"use_subpoints_{index}"))
            exercise_points = []
            for value in request.form.getlist(f"exercise_points_{index}"):
                try:
                    exercise_points.append(max(0, float(value or 0)))
                except ValueError:
                    exercise_points.append(0)
            kind = clean_choice(request.form.get(f"type_{index}"), ("multiple", "checkbox", "dropdown", "short", "paragraph", "true_false", "complete", "matching", "draw", "translate", "classify", "order", "develop", "insert_image", "grid", "extra"), "multiple")
            # Cada ejercicio tiene su propio tipo. El tipo del primer
            # ejercicio también define el tipo principal del ítem para que
            # las exportaciones existentes sigan funcionando.
            exercise_types = request.form.getlist(f"exercise_type_{index}")
            exercise_labels = [x.strip() or "Pregunta" for x in request.form.getlist(f"exercise_labels_{index}")]
            if exercise_types:
                kind = clean_choice(exercise_types[0], ("multiple", "checkbox", "dropdown", "short", "paragraph", "true_false", "complete", "matching", "draw", "translate", "classify", "order", "develop", "insert_image", "grid", "extra"), kind)
            try:
                points = max(0, float(request.form.get(f"points_{index}", "10") or 10))
            except ValueError:
                points = 10
            # Cuando el ítem usa subpuntajes, el valor del ítem debe ser la
            # suma de sus ejercicios. Esto debe ocurrir después de leer el
            # puntaje general, porque de lo contrario el valor general
            # sobrescribe silenciosamente la suma.
            if use_subpoints and exercise_points:
                points = round(sum(exercise_points), 2)
            options = [x.strip() for x in request.form.get(f"options_{index}", "").splitlines() if x.strip()]
            exercise_options = [x.strip() for x in request.form.getlist(f"exercise_options_{index}")]
            exercise_grid_rows = [x.strip() for x in request.form.getlist(f"exercise_grid_rows_{index}")]
            exercise_grid_cols = [x.strip() for x in request.form.getlist(f"exercise_grid_cols_{index}")]
            matching_left = [x.strip() for x in request.form.getlist(f"matching_left_{index}")]
            matching_right = [x.strip() for x in request.form.getlist(f"matching_right_{index}")]
            if exercise_options:
                # Compatibilidad con exportaciones actuales: el primer
                # bloque de opciones sigue disponible como options del ítem.
                first_options = next((x for x in exercise_options if x), "")
                if first_options:
                    options = [x.strip() for x in first_options.splitlines() if x.strip()]
            instruction = request.form.get(f"instruction_{index}", "").strip()
            subquestions = [x.strip() for x in request.form.get(f"subquestions_{index}", "").splitlines() if x.strip()]
            structured = [x.strip() for x in request.form.get(f"structured_{index}", "").splitlines() if x.strip()]
            if kind == "order" and structured:
                random.shuffle(structured)
            if structured:
                subquestions.extend(structured)
            grid_rows = max(0, min(30, int(request.form.get(f"grid_rows_{index}", "0") or 0)))
            grid_cols = max(0, min(20, int(request.form.get(f"grid_cols_{index}", "0") or 0)))
            grid_instruction = request.form.get(f"grid_instruction_{index}", "").strip()
            requires_justification = bool(request.form.get(f"requires_justification_{index}"))
            categories = [x.strip() for x in request.form.get(f"categories_{index}", "").splitlines() if x.strip()]
            if not request.form.get(f"grid_enabled_{index}"):
                grid_rows = grid_cols = 0
            image_paths = []
            for image in request.files.getlist(f"images_{index}"):
                if image and image.filename:
                    extension = os.path.splitext(secure_filename(image.filename))[1].lower()
                    if extension in {".png", ".jpg", ".jpeg"}:
                        filename = f"exam_{teacher_id}_{uuid.uuid4().hex}{extension}"
                        image.save(os.path.join(UPLOAD_DIR, filename))
                        image_paths.append(filename)
            questions.append({"number": index, "instruction": instruction, "text": text, "exercises": exercises, "exercise_points": exercise_points, "exercise_types": exercise_types, "exercise_labels": exercise_labels, "exercise_options": exercise_options, "exercise_grid_rows": exercise_grid_rows, "exercise_grid_cols": exercise_grid_cols, "matching_left": matching_left, "matching_right": matching_right, "use_subpoints": use_subpoints, "subquestions": subquestions, "type": kind, "points": points, "options": options, "categories": categories, "image_paths": image_paths, "grid_rows": grid_rows, "grid_cols": grid_cols, "grid_instruction": grid_instruction, "requires_justification": requires_justification})
        total = round(sum(item["points"] for item in questions), 2)
        with db() as connection:
            connection.execute("INSERT INTO exams(teacher_id,title,description,subject,grade,section,partial,exam_date,academic_year,total_points,questions_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (teacher_id, title, request.form.get("description", "").strip(), request.form.get("subject", "").strip(), request.form.get("grade", "").strip(), request.form.get("section", "").strip(), request.form.get("partial", "").strip(), request.form.get("exam_date", "").strip(), request.form.get("academic_year", "").strip(), total, json.dumps(questions, ensure_ascii=False)))
        flash(f"Examen guardado con {total:g} puntos.", "success")
        return redirect(url_for("exams_view"))
    with db() as connection:
        exams = connection.execute("SELECT * FROM exams WHERE teacher_id=? ORDER BY created_at DESC, id DESC", (teacher_id,)).fetchall()
        subject_rows = connection.execute("""
            SELECT DISTINCT s.name
            FROM subjects s
            LEFT JOIN assignments a ON a.subject_id=s.id AND a.teacher_id=?
            LEFT JOIN classes c ON c.subject_id=s.id AND c.teacher_id=?
            WHERE a.teacher_id IS NOT NULL OR c.teacher_id IS NOT NULL OR s.created_by=?
            ORDER BY s.name
        """, (teacher_id, teacher_id, teacher_id)).fetchall()
        if not subject_rows:
            subject_rows = connection.execute("SELECT name FROM subject_catalog WHERE active=1 ORDER BY name").fetchall()
        teacher_profile = connection.execute("SELECT grade,section,academic_year,teaching_level FROM teachers WHERE id=?", (teacher_id,)).fetchone()
    return render_template("exams.html", exams=exams, teacher_subjects=[row["name"] for row in subject_rows], teacher_profile=dict(teacher_profile or {}))


@app.get("/exams/<int:exam_id>")
@teacher_required
def exam_detail(exam_id):
    return "El módulo de exámenes está deshabilitado.", 404
    with db() as connection:
        exam = connection.execute("SELECT * FROM exams WHERE id=? AND teacher_id=?", (exam_id, session.get("teacher_id"))).fetchone()
        teacher_profile = connection.execute("SELECT teaching_level,academic_year FROM teachers WHERE id=?", (session.get("teacher_id"),)).fetchone()
    if not exam:
        flash("No se encontró el examen.", "error")
        return redirect(url_for("exams_view"))
    return render_template("exam_preview.html", exam=exam, questions=json.loads(exam["questions_json"] or "[]"), teacher_profile=dict(teacher_profile or {}))


@app.get("/exam-image/<filename>")
@teacher_required
def exam_image(filename):
    return "", 404
    safe_name = os.path.basename(filename)
    path = os.path.join(UPLOAD_DIR, safe_name)
    if not safe_name.startswith("exam_") or not os.path.isfile(path):
        return "", 404
    return send_file(path)


def _get_exam_for_export(exam_id):
    return None, None
    with db() as connection:
        exam = connection.execute("SELECT * FROM exams WHERE id=? AND teacher_id=?", (exam_id, session.get("teacher_id"))).fetchone()
    if not exam:
        flash("No se encontró el examen.", "error")
        return None, None
    return exam, json.loads(exam["questions_json"] or "[]")


@app.get("/exams/<int:exam_id>.pdf")
@teacher_required
def exam_pdf(exam_id):
    exam, questions = _get_exam_for_export(exam_id)
    if not exam:
        return redirect(url_for("exams_view"))
    buffer = io.BytesIO()
    styles = getSampleStyleSheet()
    styles["Title"].fontName = "Courier-Bold"
    styles["Title"].fontSize = 14
    styles["Title"].leading = 17
    styles["Normal"].fontName = "Courier"
    styles["Normal"].fontSize = 10
    styles["Normal"].leading = 13
    styles["Heading2"].fontName = "Courier-Bold"
    styles["Heading2"].fontSize = 11
    styles["Heading2"].leading = 14
    doc = SimpleDocTemplate(buffer, pagesize=letter, rightMargin=50, leftMargin=50, topMargin=45, bottomMargin=45)
    teacher = current_teacher_info() or {}
    school_name = (settings() or {}).get("school_name") or "Nombre del colegio"
    partial = exam["partial"] or ""
    exam_title = f"EXAMEN {partial} PARCIAL DE {exam['subject'] or '________________'} {exam['academic_year'] or ''}".strip()
    school_style = ParagraphStyle("exam_school", parent=styles["Normal"], alignment=TA_CENTER, fontName="Courier-Bold", fontSize=12, leading=15)
    exam_title_style = ParagraphStyle("exam_title", parent=styles["Title"], alignment=TA_CENTER, fontName="Courier-Bold", fontSize=13, leading=16)
    student_header = f"Nombres y apellidos: ______________________________________________    Grado: {exam['grade'] or '________'}    Fecha: ____/____/________"
    score_header = f"Puntaje: ____ / {exam['total_points']:g} pts    Acumulado: ______    Examen: ______    Nota parcial: ______ / 100 pts"
    story = [Paragraph(escape(school_name.upper()), school_style), Paragraph(escape(exam_title), exam_title_style), Spacer(1, 10), Paragraph(escape(student_header), styles["Normal"]), Paragraph(escape(score_header), styles["Normal"]), Spacer(1, 14)]
    labels = {"multiple":"Opción múltiple", "checkbox":"Selección múltiple", "dropdown":"Lista desplegable", "short":"Respuesta corta", "paragraph":"Párrafo", "true_false":"Verdadero o falso", "complete":"Completa", "matching":"Une con líneas", "draw":"Dibuja", "translate":"Traduce", "classify":"Clasifica", "order":"Ordena", "develop":"Desarrolla"}
    if exam["description"]:
        story.insert(5, Paragraph(escape("Instrucciones generales: " + exam["description"]), styles["Normal"]))
    roman = ("I", "II", "III", "IV")
    for q in questions:
        section = roman[q["number"] - 1] if 1 <= q["number"] <= 4 else str(q["number"])
        story.append(Paragraph(escape(f"{section}. {q.get('instruction') or 'Responde el siguiente apartado'} ({q['points']:g} pts)"), styles["Heading2"]))
        for exercise_index, exercise in enumerate(q.get("exercises") or [q["text"] or "Pregunta sin texto"], 1):
            value = q.get("exercise_points", [])[exercise_index - 1] if q.get("use_subpoints") and exercise_index <= len(q.get("exercise_points", [])) else None
            suffix = f" ({value:g} pts)" if value is not None else ""
            label = (q.get("exercise_labels") or ["Pregunta"])[exercise_index - 1] if exercise_index <= len(q.get("exercise_labels") or ["Pregunta"]) else "Pregunta"
            story.append(Paragraph(escape(f"{exercise_index} {label}: {exercise}{suffix}"), styles["Normal"]))
            exercise_type = (q.get("exercise_types") or [q.get("type", "short")])[exercise_index - 1] if exercise_index <= len(q.get("exercise_types") or [q.get("type", "short")]) else q.get("type", "short")
            exercise_option_text = (q.get("exercise_options") or [""])[exercise_index - 1] if exercise_index <= len(q.get("exercise_options") or [""]) else ""
            if exercise_type in ("multiple", "checkbox", "dropdown") and exercise_option_text:
                for option_index, option in enumerate(exercise_option_text.splitlines(), 1):
                    option = option.strip()
                    if not option:
                        continue
                    marker = "☐" if exercise_type == "checkbox" else "○"
                    letter = chr(64 + option_index) if option_index <= 26 else str(option_index)
                    story.append(Paragraph(escape(f"{letter}) {marker} {option}"), styles["Normal"]))
        for sub_index, subquestion in enumerate(q.get("subquestions", []), 1):
            if q["type"] == "true_false":
                story.append(Paragraph(escape(f"{sub_index}. {subquestion}    ☐ Verdadero    ☐ Falso"), styles["Normal"]))
                continue
            story.append(Paragraph(escape(f"{sub_index}. {subquestion}"), styles["Normal"]))
            if q["type"] == "complete":
                story.append(Paragraph("Respuesta: ________________________________________________", styles["Normal"]))
        for image_path in q.get("image_paths", []):
            full_path = os.path.join(UPLOAD_DIR, os.path.basename(image_path))
            if os.path.isfile(full_path):
                story.append(PDFImage(full_path, width=4.8 * inch, height=3.2 * inch, kind="proportional"))
        if q.get("grid_rows", 0) and q.get("grid_cols", 0):
            if q.get("grid_instruction"):
                story.append(Paragraph(escape(q["grid_instruction"]), styles["Normal"]))
            grid = [[" " for _ in range(q["grid_cols"])] for _ in range(q["grid_rows"])]
            table = Table(grid, colWidths=[1 * cm] * q["grid_cols"], rowHeights=[1 * cm] * q["grid_rows"])
            table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.6, colors.grey)]))
            story.append(table)
        if q["type"] in ("multiple", "checkbox", "dropdown") and not q.get("exercise_options"):
            for option_index, option in enumerate(q.get("options", []), 1):
                marker = "☐" if q["type"] == "checkbox" else "○"
                letter = chr(64 + option_index) if option_index <= 26 else str(option_index)
                story.append(Paragraph(escape(f"{letter}) {marker} {option}"), styles["Normal"]))
        elif q["type"] == "true_false" and not q.get("subquestions"):
            story.append(Paragraph("☐ Verdadero       ☐ Falso", styles["Normal"]))
        elif q["type"] == "paragraph":
            story.append(Paragraph("________________________________________________________________________________", styles["Normal"]))
        if q.get("requires_justification"):
            story.append(Paragraph("Justificación o procedimiento:", styles["Normal"]))
            story.append(Paragraph("________________________________________________________________________________", styles["Normal"]))
            story.append(Paragraph("________________________________________________________________________________", styles["Normal"]))
        else:
            story.append(Paragraph(escape(f"Tipo de respuesta: {labels.get(q['type'], 'Respuesta')}  ________________________________________________"), styles["Normal"]))
        story.append(Spacer(1, 12))
    def exam_page(canvas, page_doc):
        draw_standard_pdf_header(canvas, page_doc, school_name, teacher.get("academic_year") or datetime.now().year)
    doc.build(story, onFirstPage=exam_page, onLaterPages=exam_page)
    buffer.seek(0)
    return send_file(buffer, as_attachment=True, download_name=f"examen-{exam_id}.pdf", mimetype="application/pdf")


@app.get("/exams/<int:exam_id>.docx")
@teacher_required
def exam_docx(exam_id):
    exam, questions = _get_exam_for_export(exam_id)
    if not exam:
        return redirect(url_for("exams_view"))
    from docx import Document
    from docx.shared import Cm, Inches, Pt
    from docx.oxml.ns import qn
    document = Document()
    document.styles["Normal"].font.name = "Courier New"
    document.styles["Normal"]._element.rPr.rFonts.set(qn("w:eastAsia"), "Courier New")
    document.styles["Normal"].font.size = Pt(10)
    for style_name in ("Title", "Heading 1", "Heading 2"):
        style = document.styles[style_name]
        style.font.name = "Courier New"
        style._element.rPr.rFonts.set(qn("w:eastAsia"), "Courier New")
    school_name = (settings() or {}).get("school_name") or "NOMBRE DEL COLEGIO"
    exam_title = f"EXAMEN {exam['partial'] or ''} PARCIAL DE {exam['subject'] or '________________'} {exam['academic_year'] or ''}".strip()
    school_paragraph = document.add_paragraph(); school_paragraph.alignment = 1; school_paragraph.add_run(school_name.upper()).bold = True
    title_paragraph = document.add_paragraph(); title_paragraph.alignment = 1; title_paragraph.add_run(exam_title).bold = True
    if exam["description"]:
        document.add_paragraph("Instrucciones generales: " + exam["description"])
    teacher = current_teacher_info() or {}
    document.add_paragraph(f"Nombres y apellidos: ______________________________________________    Grado: {exam['grade'] or '________'}    Fecha: ____/____/________")
    document.add_paragraph(f"Puntaje: ____ / {exam['total_points']:g} pts    Acumulado: ______    Examen: ______    Nota parcial: ______ / 100 pts")
    document.add_paragraph(f"Materia: {exam['subject'] or '________________'}    Sección: {exam['section'] or '________'}    Año lectivo: {exam['academic_year'] or '________'}    Parcial: {exam['partial'] or '________'}    Docente: {teacher.get('name', '________________')}    Valor: {exam['total_points']:g} puntos")
    roman = ("I", "II", "III", "IV")
    for q in questions:
        section = roman[q["number"] - 1] if 1 <= q["number"] <= 4 else str(q["number"])
        document.add_heading(f"{section}. {q.get('instruction') or 'Responde el siguiente apartado'} ({q['points']:g} pts)", level=2)
        for exercise_index, exercise in enumerate(q.get("exercises") or [q["text"] or "Pregunta sin texto"], 1):
            value = q.get("exercise_points", [])[exercise_index - 1] if q.get("use_subpoints") and exercise_index <= len(q.get("exercise_points", [])) else None
            suffix = f" ({value:g} pts)" if value is not None else ""
            label = (q.get("exercise_labels") or ["Pregunta"])[exercise_index - 1] if exercise_index <= len(q.get("exercise_labels") or ["Pregunta"]) else "Pregunta"
            exercise_paragraph = document.add_paragraph()
            exercise_paragraph.add_run(f"{exercise_index} {label}: ").bold = True
            exercise_paragraph.add_run(f"{exercise}{suffix}")
            exercise_type = (q.get("exercise_types") or [q.get("type", "short")])[exercise_index - 1] if exercise_index <= len(q.get("exercise_types") or [q.get("type", "short")]) else q.get("type", "short")
            exercise_option_text = (q.get("exercise_options") or [""])[exercise_index - 1] if exercise_index <= len(q.get("exercise_options") or [""]) else ""
            if exercise_type in ("multiple", "checkbox", "dropdown") and exercise_option_text:
                for option_index, option in enumerate(exercise_option_text.splitlines(), 1):
                    option = option.strip()
                    if option:
                        marker = "☐" if exercise_type == "checkbox" else "○"
                        letter = chr(64 + option_index) if option_index <= 26 else str(option_index)
                        document.add_paragraph(f"{letter}) {marker} {option}")
        for sub_index, subquestion in enumerate(q.get("subquestions", []), 1):
            if q["type"] == "true_false":
                document.add_paragraph(f"{sub_index}. {subquestion}    ☐ Verdadero    ☐ Falso")
                continue
            document.add_paragraph(f"{sub_index}. {subquestion}")
            if q["type"] == "complete":
                document.add_paragraph("Respuesta: ________________________________________________")
        for image_path in q.get("image_paths", []):
            full_path = os.path.join(UPLOAD_DIR, os.path.basename(image_path))
            if os.path.isfile(full_path):
                document.add_picture(full_path, width=Inches(5.5))
        if q.get("grid_rows", 0) and q.get("grid_cols", 0):
            if q.get("grid_instruction"):
                document.add_paragraph(q["grid_instruction"])
            table = document.add_table(rows=q["grid_rows"], cols=q["grid_cols"])
            table.style = "Table Grid"
            for row in table.rows:
                for cell in row.cells:
                    cell.width = Cm(1)
        if q["type"] in ("multiple", "checkbox", "dropdown") and not q.get("exercise_options"):
            for option_index, option in enumerate(q.get("options", []), 1):
                letter = chr(64 + option_index) if option_index <= 26 else str(option_index)
                document.add_paragraph(f"{letter}) " + ("☐ " if q["type"] == "checkbox" else "○ ") + option)
        elif q["type"] == "true_false" and not q.get("subquestions"):
            document.add_paragraph("☐ Verdadero       ☐ Falso")
        elif q["type"] == "paragraph":
            document.add_paragraph("________________________________________________________________________________\n________________________________________________________________________________")
        else:
            document.add_paragraph("Respuesta: ________________________________________________________________")
        if q.get("requires_justification"):
            document.add_paragraph("Justificación o procedimiento:")
            document.add_paragraph("________________________________________________________________________________")
    buffer = io.BytesIO()
    document.save(buffer)
    buffer.seek(0)
    return send_file(buffer, as_attachment=True, download_name=f"examen-{exam_id}.docx", mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document")


@app.post("/enrollment/register")
@teacher_required
@workflow_required(3)
def enrollment_register():
    """Register a student from the standalone enrollment module."""
    teacher_id = session.get("teacher_id")
    if not (teacher_is_admin(teacher_id) or teacher_is_director(teacher_id) or is_guide_teacher(teacher_id)):
        flash("No tienes permiso para registrar matrículas.", "error")
        return redirect(url_for("enrollment"))
    code = request.form.get("code", "").strip()
    name = request.form.get("name", "").strip()
    section = request.form.get("section", "").strip()
    birth_date = request.form.get("birth_date", "").strip()
    gender = request.form.get("gender", "").strip()
    academic_situation = request.form.get("academic_situation", "Regular").strip() or "Regular"
    guardian_name = request.form.get("guardian_name", "").strip()
    guardian_relationship = request.form.get("guardian_relationship", "").strip()
    guardian_phone = request.form.get("guardian_phone", "").strip()
    guardian_alt_phone = request.form.get("guardian_alt_phone", "").strip()
    emergency_contact_name = request.form.get("emergency_contact_name", "").strip()
    emergency_contact_relationship = request.form.get("emergency_contact_relationship", "").strip()
    emergency_contact_phone = request.form.get("emergency_contact_phone", "").strip()
    address = request.form.get("address", "").strip()
    health_notes = request.form.get("health_notes", "").strip()
    extra_fields = {key: request.form.get(key, "").strip() for key in (
        "enrollment_date", "academic_year", "previous_school", "previous_grade",
        "birth_certificate_status", "identity_document_status", "certificate_status",
        "special_needs", "blood_type", "allergies", "authorized_medications",
        "inclusion_condition", "inclusion_needs", "inclusion_communication", "inclusion_sensory",
        "inclusion_strategies", "inclusion_adjustments", "inclusion_followup",
        "authorized_pickup", "transport_route", "administrative_notes")}
    extra_fields["enrollment_date"] = extra_fields["enrollment_date"] or datetime.now().date().isoformat()
    group_id = request.form.get("group_id", type=int)
    class_ids = [int(value) for value in request.form.getlist("class_id") if value.isdigit()]
    if not code or not name or not group_id:
        flash("Código, nombre y grupo son obligatorios.", "error")
        return redirect(url_for("enrollment"))
    if birth_date:
        try:
            if datetime.strptime(birth_date, "%Y-%m-%d").date() > datetime.now().date():
                flash("La fecha de nacimiento no puede ser futura.", "error")
                return redirect(url_for("enrollment"))
        except ValueError:
            flash("La fecha de nacimiento no es válida.", "error")
            return redirect(url_for("enrollment"))
    with db() as connection:
        group = connection.execute("SELECT id,teacher_id,academic_year FROM groups WHERE id=?", (group_id,)).fetchone()
        if not group or (is_guide_teacher(teacher_id) and not teacher_is_admin(teacher_id) and group["teacher_id"] != teacher_id):
            flash("El grupo seleccionado no está disponible para tu cuenta.", "error")
            return redirect(url_for("enrollment"))
        valid_classes = {row["id"] for row in connection.execute("SELECT id FROM classes WHERE group_id=?", (group_id,)).fetchall()}
        extra_fields["academic_year"] = extra_fields["academic_year"] or (group["academic_year"] or "")
        class_ids = [class_id for class_id in class_ids if class_id in valid_classes]
        try:
            existing = connection.execute("SELECT id FROM students WHERE code=? COLLATE NOCASE", (code,)).fetchone()
            if existing:
                student_id = existing["id"]
                values = {"name": name, "section": section, "birth_date": birth_date, "gender": gender, "academic_situation": academic_situation,
                          "guardian_name": guardian_name, "guardian_relationship": guardian_relationship, "guardian_phone": guardian_phone,
                          "guardian_alt_phone": guardian_alt_phone, "emergency_contact_name": emergency_contact_name,
                          "emergency_contact_relationship": emergency_contact_relationship, "emergency_contact_phone": emergency_contact_phone,
                          "address": address, "health_notes": health_notes, "group_id": group_id, "teacher_id": teacher_id, **extra_fields}
                assignments = ",".join(f"{key}=?" for key in values)
                connection.execute(f"UPDATE students SET {assignments},enrollment_status='active' WHERE id=?", (*values.values(), student_id))
            else:
                values = {"code": code, "name": name, "section": section, "birth_date": birth_date, "gender": gender, "academic_situation": academic_situation,
                          "guardian_name": guardian_name, "guardian_relationship": guardian_relationship, "guardian_phone": guardian_phone,
                          "guardian_alt_phone": guardian_alt_phone, "emergency_contact_name": emergency_contact_name,
                          "emergency_contact_relationship": emergency_contact_relationship, "emergency_contact_phone": emergency_contact_phone,
                          "address": address, "health_notes": health_notes, "group_id": group_id, "teacher_id": teacher_id, **extra_fields}
                columns_sql = ",".join(values)
                connection.execute(f"INSERT INTO students({columns_sql}) VALUES({','.join('?' for _ in values)})", tuple(values.values()))
                student_id = connection.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
            connection.execute("DELETE FROM student_classes WHERE student_id=?", (student_id,))
            connection.executemany("INSERT OR IGNORE INTO student_classes(student_id,class_id) VALUES(?,?)", [(student_id, class_id) for class_id in class_ids])
            flash("Matrícula registrada y expediente reutilizado correctamente." if existing else "Matrícula registrada correctamente.", "success")
        except sqlite3.IntegrityError:
            flash("No se pudo registrar la matrícula. Verifica que el código no esté repetido.", "error")
    return redirect(url_for("enrollment"))


@app.get("/enrollment/<int:student_id>/print")
@teacher_required
def print_enrollment(student_id):
    teacher_id = session.get("teacher_id")
    with db() as connection:
        student = connection.execute("""SELECT s.*,g.name AS group_name,g.academic_year FROM students s
            LEFT JOIN groups g ON g.id=s.group_id WHERE s.id=?""", (student_id,)).fetchone()
    if not student or not (teacher_is_admin(teacher_id) or teacher_is_director(teacher_id) or teacher_is_secretary(teacher_id) or teacher_can_access_student(student_id, teacher_id)):
        flash("No tienes permiso para imprimir esta matrícula.", "error")
        return redirect(url_for("enrollment"))
    from datetime import date
    age = "No registrada"
    if student["birth_date"]:
        try:
            born = date.fromisoformat(student["birth_date"]); today = date.today()
            age = str(today.year - born.year - ((today.month, today.day) < (born.month, born.day)))
        except ValueError:
            pass
    # Legal vertical: 8.5 x 14 in. Keep the table within the printable width
    # (8.5 - 2*0.45 = 7.6 in) so long values wrap instead of being clipped.
    output = io.BytesIO(); document = SimpleDocTemplate(output, pagesize=legal, rightMargin=32, leftMargin=32, topMargin=34, bottomMargin=34)
    styles = getSampleStyleSheet(); title = ParagraphStyle("enrollment_print_title", parent=styles["Title"], fontName="Courier-Bold", fontSize=16, leading=20, alignment=TA_CENTER, textColor=colors.black); sub = ParagraphStyle("enrollment_print_sub", parent=styles["Normal"], fontName="Courier", fontSize=9, alignment=TA_CENTER, textColor=colors.black); label = ParagraphStyle("enrollment_print_label", parent=styles["Normal"], fontName="Courier-Bold", fontSize=8, textColor=colors.black); value = ParagraphStyle("enrollment_print_value", parent=styles["Normal"], fontName="Courier", fontSize=9, textColor=colors.black)
    def cell(name, val): return [Paragraph(escape(name), label), Paragraph(escape(str(val or "No registrado")), value)]
    story = [Paragraph(escape(settings(teacher_id).get("school_name") or "Centro educativo"), title), Paragraph("FICHA DE MATRÍCULA DEL ESTUDIANTE", title), Spacer(1, 5), Paragraph(escape(f"Año lectivo: {student['academic_year'] or 'No registrado'} · Grupo: {student['group_name'] or 'No registrado'}"), sub), Spacer(1, 14)]
    sections = [("1. Datos del estudiante", [("Código", student["code"]), ("Nombre completo", student["name"]), ("Fecha de nacimiento", student["birth_date"]), ("Edad", f"{age} años"), ("Género", student["gender"]), ("Situación académica", student["academic_situation"])]), ("2. Información familiar", [("Madre, padre o tutor", student["guardian_name"]), ("Parentesco", student["guardian_relationship"]), ("Teléfono principal", student["guardian_phone"]), ("Teléfono alternativo", student["guardian_alt_phone"]), ("Dirección", student["address"])]), ("3. Contacto de emergencia", [("Nombre", student["emergency_contact_name"]), ("Parentesco", student["emergency_contact_relationship"]), ("Teléfono", student["emergency_contact_phone"]), ("Información de salud", student["health_notes"])])]
    for heading, rows in sections:
        story.extend([Spacer(1, 8), Paragraph(heading, ParagraphStyle("enrollment_section_" + heading[:1], parent=styles["Heading3"], fontName="Courier-Bold", alignment=TA_CENTER, textColor=colors.black))]); table = Table([cell(name, val) for name, val in rows], colWidths=[1.8*inch, 5.2*inch], repeatRows=0); table.setStyle(TableStyle([("GRID",(0,0),(-1,-1),.4,colors.HexColor("#9aa8b6")),("BACKGROUND",(0,0),(0,-1),colors.HexColor("#eef3f7")),("FONTNAME",(0,0),(-1,-1),"Courier"),("VALIGN",(0,0),(-1,-1),"TOP"),("LEFTPADDING",(0,0),(-1,-1),6),("RIGHTPADDING",(0,0),(-1,-1),6),("TOPPADDING",(0,0),(-1,-1),5),("BOTTOMPADDING",(0,0),(-1,-1),5)])); story.append(table)
    observations_box = Table([[Paragraph("Observaciones", label)]], colWidths=[7.0*inch], rowHeights=[.8*inch])
    observations_box.setStyle(TableStyle([
        ("BOX", (0,0), (-1,-1), .6, colors.HexColor("#9aa8b6")),
        ("VALIGN", (0,0), (-1,-1), "TOP"),
        ("LEFTPADDING", (0,0), (-1,-1), 8),
        ("RIGHTPADDING", (0,0), (-1,-1), 8),
        ("TOPPADDING", (0,0), (-1,-1), 8),
        ("BOTTOMPADDING", (0,0), (-1,-1), 8),
    ]))
    story.extend([Spacer(1, 18), observations_box, Spacer(1, 24), Table([["______________________________", "______________________________"],["Firma del padre, madre o tutor", "Firma del responsable de matrícula"]], colWidths=[3.5*inch,3.5*inch], style=TableStyle([("ALIGN",(0,0),(-1,-1),"CENTER"),("FONTSIZE",(0,0),(-1,-1),8)]))])
    def enrollment_page(canvas, doc):
        draw_standard_pdf_header(canvas, doc, settings(teacher_id).get("school_name") or "Centro educativo", student["academic_year"] or datetime.now().year)
    document.build(story, onFirstPage=enrollment_page, onLaterPages=enrollment_page); output.seek(0)
    return send_file(output, mimetype="application/pdf", as_attachment=True, download_name=f"ficha-matricula-{student['code'] or student_id}.pdf")


@app.get("/enrollment/<int:student_id>/word")
@teacher_required
def word_enrollment(student_id):
    """Download an editable Word version of an enrollment record."""
    teacher_id = session.get("teacher_id")
    with db() as connection:
        student = connection.execute("""SELECT s.*,g.name AS group_name,g.academic_year FROM students s
            LEFT JOIN groups g ON g.id=s.group_id WHERE s.id=?""", (student_id,)).fetchone()
    if not student or not (teacher_is_admin(teacher_id) or teacher_is_director(teacher_id) or teacher_is_secretary(teacher_id) or teacher_can_access_student(student_id, teacher_id)):
        flash("No tienes permiso para descargar esta matrícula.", "error")
        return redirect(url_for("enrollment"))

    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt

    document = Document()
    section = document.sections[0]
    section.top_margin = Inches(.55)
    section.bottom_margin = Inches(.55)
    section.left_margin = Inches(.65)
    section.right_margin = Inches(.65)
    for style in document.styles:
        if hasattr(style, "font"):
            style.font.name = "Courier New"
            style._element.rPr.rFonts.set(qn("w:eastAsia"), "Courier New")

    school_name = settings(teacher_id).get("school_name") or "Centro educativo"
    heading = document.add_paragraph()
    heading.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = heading.add_run(school_name.upper())
    run.bold = True
    run.font.size = Pt(16)
    heading2 = document.add_paragraph()
    heading2.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = heading2.add_run("FICHA DE MATRÍCULA DEL ESTUDIANTE")
    run.bold = True
    run.font.size = Pt(14)
    subtitle = document.add_paragraph(
        f"Año lectivo: {student['academic_year'] or 'No registrado'} · Grupo: {student['group_name'] or 'No registrado'}"
    )
    subtitle.alignment = WD_ALIGN_PARAGRAPH.CENTER

    def add_section(title, rows):
        paragraph = document.add_paragraph()
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = paragraph.add_run(title)
        run.bold = True
        table = document.add_table(rows=0, cols=2)
        table.style = "Table Grid"
        table.alignment = WD_TABLE_ALIGNMENT.CENTER
        for label, value in rows:
            cells = table.add_row().cells
            cells[0].text = label
            cells[1].text = str(value or "No registrado")
            for cell in cells:
                for paragraph in cell.paragraphs:
                    for run in paragraph.runs:
                        run.font.name = "Courier New"
                        run._element.rPr.rFonts.set(qn("w:eastAsia"), "Courier New")
            for run in cells[0].paragraphs[0].runs:
                run.bold = True
        document.add_paragraph()

    add_section("1. Datos del estudiante", [
        ("Código", student["code"]), ("Nombre completo", student["name"]),
        ("Fecha de nacimiento", student["birth_date"]), ("Género", student["gender"]),
        ("Situación académica", student["academic_situation"]),
    ])
    add_section("2. Información familiar", [
        ("Madre, padre o tutor", student["guardian_name"]),
        ("Parentesco", student["guardian_relationship"]),
        ("Teléfono principal", student["guardian_phone"]),
        ("Teléfono alternativo", student["guardian_alt_phone"]),
        ("Dirección", student["address"]),
    ])
    add_section("3. Contacto de emergencia y salud", [
        ("Nombre", student["emergency_contact_name"]),
        ("Parentesco", student["emergency_contact_relationship"]),
        ("Teléfono", student["emergency_contact_phone"]),
        ("Información de salud", student["health_notes"]),
    ])
    observations = document.add_paragraph("Observaciones:")
    observations.alignment = WD_ALIGN_PARAGRAPH.LEFT
    document.add_paragraph("\n")
    document.add_paragraph("\n\n______________________________                 ______________________________")
    signatures = document.add_paragraph("Firma del padre, madre o tutor                         Firma del responsable de matrícula")
    signatures.alignment = WD_ALIGN_PARAGRAPH.CENTER

    output = io.BytesIO()
    document.save(output)
    output.seek(0)
    return send_file(output, mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                     as_attachment=True, download_name=f"ficha-matricula-{student['code'] or student_id}.docx")


@app.get("/enrollment")
@teacher_required
def enrollment():
    """Panel central de matrícula y consulta de expedientes."""
    teacher_id = session.get("teacher_id")
    is_admin = teacher_is_admin(teacher_id)
    is_director = teacher_is_director(teacher_id)
    is_secretary = teacher_is_secretary(teacher_id)
    is_guide = is_guide_teacher(teacher_id)
    if not (is_admin or is_director or is_secretary or is_guide):
        flash("No tienes permiso para consultar el módulo de matrículas.", "error")
        return redirect(url_for("index"))
    with db() as connection:
        if is_admin or is_director or is_secretary:
            group_rows = connection.execute("""
                SELECT g.*, t.name AS guide_name,
                       COUNT(DISTINCT CASE WHEN s.enrollment_status='active' THEN s.id END) AS active_students,
                       COUNT(DISTINCT CASE WHEN s.enrollment_status='withdrawn' THEN s.id END) AS withdrawn_students
                FROM groups g LEFT JOIN teachers t ON t.id=g.teacher_id
                LEFT JOIN students s ON s.group_id=g.id
                GROUP BY g.id ORDER BY g.academic_year DESC, g.name
            """).fetchall()
            student_scope = "WHERE 1=1"
            student_params = ()
        else:
            group_rows = connection.execute("""
                SELECT g.*, t.name AS guide_name,
                       COUNT(DISTINCT CASE WHEN s.enrollment_status='active' THEN s.id END) AS active_students,
                       COUNT(DISTINCT CASE WHEN s.enrollment_status='withdrawn' THEN s.id END) AS withdrawn_students
                FROM groups g LEFT JOIN teachers t ON t.id=g.teacher_id
                LEFT JOIN students s ON s.group_id=g.id
                WHERE g.teacher_id=? GROUP BY g.id ORDER BY g.academic_year DESC, g.name
            """, (teacher_id,)).fetchall()
            student_scope = "WHERE g.teacher_id=?"
            student_params = (teacher_id,)
        enrollment_classes = [dict(row) for row in connection.execute("""
            SELECT c.id,c.name,c.group_id,s.name AS subject_name,g.name AS group_name
            FROM classes c LEFT JOIN subjects s ON s.id=c.subject_id
            JOIN groups g ON g.id=c.group_id
            ORDER BY g.academic_year DESC,g.name,s.name,c.name
        """).fetchall()]
        recent_students = connection.execute(f"""
            SELECT s.id,s.code,s.name,s.section,s.enrollment_status,g.id AS group_id,g.name AS group_name,
                   s.created_at, COUNT(DISTINCT sc.class_id) AS class_count
            FROM students s LEFT JOIN groups g ON g.id=s.group_id
            LEFT JOIN student_classes sc ON sc.student_id=s.id
            {student_scope}
            GROUP BY s.id ORDER BY s.created_at DESC, s.name LIMIT 12
        """, student_params).fetchall()
        active_count = connection.execute(f"SELECT COUNT(*) AS n FROM students s LEFT JOIN groups g ON g.id=s.group_id {student_scope} AND s.enrollment_status='active'", student_params).fetchone()["n"]
        withdrawn_count = connection.execute(f"SELECT COUNT(*) AS n FROM students s LEFT JOIN groups g ON g.id=s.group_id {student_scope} AND s.enrollment_status='withdrawn'", student_params).fetchone()["n"]
    return render_template("enrollment.html", groups=group_rows, recent_students=recent_students,
                           enrollment_classes=enrollment_classes,
                           active_count=active_count, withdrawn_count=withdrawn_count,
                           is_admin=is_admin, is_director=is_director, is_secretary=is_secretary,
                           is_guide=is_guide, can_manage=is_admin or is_director or is_guide)


@app.route("/students", methods=["GET", "POST"])
@teacher_required
@workflow_required(3)
def students():
    teacher_id = session.get("teacher_id")
    if request.method == "POST":
        if not (teacher_is_admin(teacher_id) or teacher_is_director(teacher_id)):
            flash("Solo el director o administrador puede registrar estudiantes.", "error")
            return redirect(url_for("students"))
        data = {key: request.form.get(key, "").strip() for key in ("code", "name", "subject", "section")}
        group_id = request.form.get("group_id", type=int)
        class_ids = [int(value) for value in request.form.getlist("class_id") if value.isdigit()]
        if not data["code"] or not data["name"]:
            flash("Código y nombre son obligatorios.", "error")
        else:
            try:
                with db() as connection:
                    connection.execute("INSERT INTO students(code,name,subject,section,group_id,teacher_id) VALUES(?,?,?,?,?,?)", (*data.values(), group_id, teacher_id))
                    student_id = connection.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
                    for class_id in class_ids:
                        connection.execute("""
                            INSERT OR IGNORE INTO student_classes(student_id,class_id)
                            SELECT ?,c.id FROM classes c
                            JOIN teachers t ON t.id=c.teacher_id
                            JOIN teacher_roles tr ON tr.teacher_id=t.id AND tr.role='teacher'
                            WHERE c.id=? AND c.group_id=?
                        """, (student_id, class_id, group_id))
                flash("Estudiante registrado.", "success")
                return redirect(url_for("students"))
            except sqlite3.IntegrityError:
                flash("Ese código ya existe.", "error")
    search = request.args.get("q", "").strip()
    subject_search = request.args.get("subject", "").strip()
    record_filter = request.args.get("records", "").strip()
    status_filter = request.args.get("status", "active").strip()
    if status_filter not in ("active", "withdrawn", "all"):
        status_filter = "active"
    filter_group = request.args.get("group_id", type=int)
    is_guide = is_guide_teacher(teacher_id)
    is_admin = teacher_is_admin(teacher_id)
    is_director = teacher_is_director(teacher_id)
    is_secretary = teacher_is_secretary(teacher_id)
    can_withdraw = is_guide or is_admin or teacher_is_director(teacher_id)
    with db() as connection:
        if is_admin or is_secretary or is_director:
            query = """SELECT s.*, g.name AS group_name, MIN(sc.class_id) AS class_id,
                GROUP_CONCAT(DISTINCT c.name) AS class_name,
                GROUP_CONCAT(DISTINCT subj.name) AS enrolled_subjects,
                GROUP_CONCAT(DISTINCT sc.class_id) AS enrolled_class_ids,
                COUNT(DISTINCT pg.id) AS grade_records
                FROM students s LEFT JOIN groups g ON g.id=s.group_id
                LEFT JOIN student_classes sc ON sc.student_id=s.id
                LEFT JOIN classes c ON c.id=sc.class_id
                LEFT JOIN subjects subj ON subj.id=c.subject_id
                LEFT JOIN partial_grades pg ON pg.student_id=s.id WHERE 1=1"""
            params = []
        elif is_guide:
            query = """
                SELECT s.*, g.name AS group_name, MIN(sc.class_id) AS class_id,
                       GROUP_CONCAT(DISTINCT c.name) AS class_name,
                       GROUP_CONCAT(DISTINCT subj.name) AS enrolled_subjects,
                       GROUP_CONCAT(DISTINCT sc.class_id) AS enrolled_class_ids,
                       COUNT(DISTINCT pg.id) AS grade_records
                FROM students s LEFT JOIN groups g ON g.id=s.group_id
                LEFT JOIN student_classes sc ON sc.student_id=s.id
                LEFT JOIN classes c ON c.id=sc.class_id
                LEFT JOIN subjects subj ON subj.id=c.subject_id
                LEFT JOIN partial_grades pg ON pg.student_id=s.id
                WHERE (g.teacher_id=? OR (s.group_id IS NULL AND s.teacher_id=?))
            """
            params = [teacher_id, teacher_id]
        else:
            query = """
                SELECT s.*, g.name AS group_name, MIN(sc.class_id) AS class_id,
                       GROUP_CONCAT(DISTINCT c.name) AS class_name,
                       GROUP_CONCAT(DISTINCT subj.name) AS enrolled_subjects,
                       GROUP_CONCAT(DISTINCT sc.class_id) AS enrolled_class_ids,
                       COUNT(DISTINCT pg.id) AS grade_records
                FROM students s
                LEFT JOIN groups g ON g.id=s.group_id
                LEFT JOIN student_classes sc ON sc.student_id=s.id
                LEFT JOIN classes c ON c.id=sc.class_id
                LEFT JOIN subjects subj ON subj.id=c.subject_id
                LEFT JOIN partial_grades pg ON pg.student_id=s.id
                WHERE c.teacher_id=?
            """
            params = [teacher_id]
        if status_filter != "all":
            query += " AND s.enrollment_status=?"; params.append(status_filter)
        if search:
            query += " AND (s.name LIKE ? OR s.code LIKE ?)"; params += [f"%{search}%", f"%{search}%"]
        if subject_search:
            query += " AND EXISTS (SELECT 1 FROM student_classes fsc JOIN classes fc ON fc.id=fsc.class_id JOIN subjects fs ON fs.id=fc.subject_id WHERE fsc.student_id=s.id AND fs.name LIKE ?)"; params.append(f"%{subject_search}%")
        if filter_group:
            query += " AND s.group_id=?"; params.append(filter_group)
        if record_filter == "with":
            query += " AND EXISTS (SELECT 1 FROM partial_grades fpg WHERE fpg.student_id=s.id)"
        elif record_filter == "without":
            query += " AND NOT EXISTS (SELECT 1 FROM partial_grades fpg WHERE fpg.student_id=s.id)"
        query += " GROUP BY s.id ORDER BY s.name"
        rows = connection.execute(query, params).fetchall()
        group_rows = connection.execute("SELECT * FROM groups ORDER BY name" if is_admin or is_secretary or is_director else "SELECT * FROM groups WHERE teacher_id=? ORDER BY name", (() if is_admin or is_secretary or is_director else (teacher_id,))).fetchall()
        if is_guide:
            class_rows = connection.execute("""SELECT c.*, s.name AS subject_name, t.name AS teacher_name
                FROM classes c LEFT JOIN subjects s ON s.id=c.subject_id
                LEFT JOIN teachers t ON t.id=c.teacher_id
                JOIN groups g ON g.id=c.group_id AND g.teacher_id=? ORDER BY c.name""", (teacher_id,)).fetchall()
        elif is_admin or is_secretary or is_director:
            class_rows = connection.execute("""SELECT c.*, s.name AS subject_name, t.name AS teacher_name
                FROM classes c LEFT JOIN subjects s ON s.id=c.subject_id
                LEFT JOIN teachers t ON t.id=c.teacher_id ORDER BY c.name""").fetchall()
        else:
            class_rows = connection.execute("""SELECT c.*, s.name AS subject_name, t.name AS teacher_name
                FROM classes c LEFT JOIN subjects s ON s.id=c.subject_id
                LEFT JOIN teachers t ON t.id=c.teacher_id
                WHERE c.teacher_id=? ORDER BY c.name""", (teacher_id,)).fetchall()
    return render_template("students.html", students=rows, groups=group_rows, classes=class_rows, search=search, subject_search=subject_search, record_filter=record_filter, status_filter=status_filter, filter_group=filter_group, is_guide=is_guide, is_admin=is_admin, is_director=is_director, is_secretary=is_secretary, can_withdraw=can_withdraw, read_only=is_admin or is_secretary or is_director)


@app.post("/students/<int:student_id>/delete")
@teacher_required
def delete_student(student_id):
    teacher_id = session.get("teacher_id")
    if is_guide_teacher(teacher_id):
        if not teacher_can_access_student(student_id, teacher_id):
            flash("No puedes dar de baja a un estudiante fuera de tus grupos.", "error")
            return redirect(url_for("students"))
    elif not (teacher_is_admin(teacher_id) or teacher_is_director(teacher_id)):
        flash("Solo el docente guía, director o administrador puede dar de baja a un estudiante.", "error")
        return redirect(url_for("students"))

    note = request.form.get("withdrawal_note", "").strip()
    if not note:
        flash("Escribe una nota o motivo para registrar la baja.", "error")
        return redirect(url_for("students"))

    with db() as connection:
        student = connection.execute(
            "SELECT id,enrollment_status FROM students WHERE id=?",
            (student_id,),
        ).fetchone()
        if not student:
            flash("No se encontró al estudiante.", "error")
            return redirect(url_for("students"))
        if student["enrollment_status"] == "withdrawn":
            flash("Este estudiante ya está dado de baja.", "error")
            return redirect(url_for("students", status="withdrawn"))

        grade_summary = connection.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN COALESCE(status,'En proceso') NOT IN ('Entregado','Cerrado')
                            THEN 1 ELSE 0 END) AS pending
            FROM partial_grades WHERE student_id=?
            """,
            (student_id,),
        ).fetchone()
        missing_subjects = connection.execute(
            """
            SELECT DISTINCT subj.name
            FROM student_classes sc
            JOIN classes c ON c.id=sc.class_id
            JOIN subjects subj ON subj.id=c.subject_id
            WHERE sc.student_id=?
              AND NOT EXISTS (
                  SELECT 1 FROM partial_grades pg
                  WHERE pg.student_id=sc.student_id AND pg.subject_id=c.subject_id
              )
            ORDER BY subj.name
            """,
            (student_id,),
        ).fetchall()
        total_grades = grade_summary["total"] or 0
        pending_grades = grade_summary["pending"] or 0
        academic_notes = []
        if total_grades:
            academic_notes.append(f"{total_grades} registro(s) de notas conservados.")
        else:
            academic_notes.append("Sin calificaciones registradas.")
        if pending_grades:
            academic_notes.append(f"{pending_grades} registro(s) de notas en proceso.")
        if missing_subjects:
            subjects = ", ".join(row["name"] for row in missing_subjects)
            academic_notes.append(f"Materias sin calificaciones registradas: {subjects}.")
        today = datetime.now().strftime("%Y-%m-%d")
        saved_note = f"{note}\n\nEstado académico al dar de baja: {' '.join(academic_notes)}"
        connection.execute(
            """
            UPDATE students
            SET enrollment_status='withdrawn',withdrawal_date=?,withdrawal_note=?
            WHERE id=?
            """,
            (today, saved_note, student_id),
        )
    flash("Baja registrada. La matrícula y todos los registros de notas se conservaron.", "success")
    return redirect(url_for("students"))


@app.post("/students/<int:student_id>/restore")
@teacher_required
def restore_student(student_id):
    teacher_id = session.get("teacher_id")
    if not (teacher_is_admin(teacher_id) or teacher_is_director(teacher_id) or (is_guide_teacher(teacher_id) and teacher_can_access_student(student_id, teacher_id))):
        flash("No tienes permiso para restablecer esta matrícula.", "error")
        return redirect(url_for("students", status="withdrawn"))
    with db() as connection:
        connection.execute("UPDATE students SET enrollment_status='active',withdrawal_date='',withdrawal_note='' WHERE id=? AND enrollment_status='withdrawn'", (student_id,))
    flash("Estudiante restablecido como matrícula activa.", "success")
    return redirect(url_for("students", status="withdrawn"))


@app.get("/students/<int:student_id>/export-record")
@teacher_required
def export_student_record(student_id):
    teacher_id = session.get("teacher_id")
    if not (teacher_is_admin(teacher_id) or teacher_is_director(teacher_id) or teacher_is_secretary(teacher_id) or (is_guide_teacher(teacher_id) and teacher_can_access_student(student_id, teacher_id))):
        return "No autorizado", 403
    with db() as connection:
        student = connection.execute("SELECT * FROM students WHERE id=?", (student_id,)).fetchone()
        grades = connection.execute("SELECT pg.*,s.name AS subject_name FROM partial_grades pg LEFT JOIN subjects s ON s.id=pg.subject_id WHERE pg.student_id=? ORDER BY s.name,pg.partial", (student_id,)).fetchall()
        conduct = connection.execute("SELECT * FROM conduct_evaluations WHERE student_id=? ORDER BY partial", (student_id,)).fetchall()
    if not student:
        return "Estudiante no encontrado", 404
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Tipo", "Asignatura", "Parcial", "Cuantitativa", "Cualitativa", "Detalle"])
    for row in grades:
        writer.writerow(["Nota", row["subject_name"] or "", partial_name(row["partial"]), grade_value(row), "", row["comments"] or ""])
    for row in conduct:
        writer.writerow(["Conducta", "Conducta", partial_name(row["partial"]), row["quantitative"] or "", qualitative_learning_label(row["quantitative"]) if row["quantitative"] is not None else "", f"Criterios: {row['criteria'] or ''}; Incidentes: {row['incidents'] or ''}; Observaciones: {row['observations'] or ''}"])
    response = make_response(output.getvalue())
    response.headers["Content-Type"] = "text/csv; charset=utf-8"
    response.headers["Content-Disposition"] = f"attachment; filename=expediente-{student['code']}.csv"
    return response


@app.post("/students/<int:student_id>/permanent-delete")
@teacher_required
def permanently_delete_student(student_id):
    teacher_id = session.get("teacher_id")
    if not (teacher_is_admin(teacher_id) or teacher_is_director(teacher_id)):
        flash("Solo Admin o Dirección puede eliminar definitivamente un expediente.", "error")
        return redirect(url_for("students", status="withdrawn"))
    with db() as connection:
        student = connection.execute("SELECT id,enrollment_status FROM students WHERE id=?", (student_id,)).fetchone()
        if not student or student["enrollment_status"] != "withdrawn":
            flash("Solo se pueden eliminar definitivamente estudiantes dados de baja.", "error")
            return redirect(url_for("students", status="withdrawn"))
        connection.execute("DELETE FROM students WHERE id=?", (student_id,))
    flash("Expediente eliminado definitivamente.", "success")
    return redirect(url_for("students", status="withdrawn"))


@app.post("/students/<int:student_id>/group")
@teacher_required
def change_student_group(student_id):
    teacher_id = session.get("teacher_id")
    if is_guide_teacher(teacher_id) and not teacher_can_access_student(student_id, teacher_id):
        flash("No puedes cambiar un estudiante fuera de tus grupos.", "error")
        return redirect(url_for("students"))
    if not (is_guide_teacher(teacher_id) or teacher_is_admin(teacher_id) or teacher_is_director(teacher_id)):
        flash("No tienes permiso para cambiar el grupo del estudiante.", "error")
        return redirect(url_for("students"))
    group_id = request.form.get("group_id", type=int)
    with db() as connection:
        valid_group = connection.execute("SELECT 1 FROM groups WHERE id=?", (group_id,)).fetchone()
        if not valid_group:
            flash("El grupo seleccionado no existe.", "error")
            return redirect(url_for("students"))
        connection.execute("UPDATE students SET group_id=? WHERE id=? AND enrollment_status='active'", (group_id, student_id))
        connection.execute("DELETE FROM student_classes WHERE student_id=?", (student_id,))
    flash("Grupo del estudiante actualizado.", "success")
    return redirect(url_for("students"))


@app.post("/students/<int:student_id>/classes")
@teacher_required
def change_student_classes(student_id):
    teacher_id = session.get("teacher_id")
    if is_guide_teacher(teacher_id) and not teacher_can_access_student(student_id, teacher_id):
        flash("No puedes cambiar materias fuera de tus grupos.", "error")
        return redirect(url_for("students"))
    if not (is_guide_teacher(teacher_id) or teacher_is_admin(teacher_id) or teacher_is_director(teacher_id)):
        flash("No tienes permiso para cambiar las materias del estudiante.", "error")
        return redirect(url_for("students"))
    class_ids = [int(value) for value in request.form.getlist("class_id") if value.isdigit()]
    with db() as connection:
        connection.execute("DELETE FROM student_classes WHERE student_id=?", (student_id,))
        student = connection.execute("SELECT group_id FROM students WHERE id=?", (student_id,)).fetchone()
        group = connection.execute("SELECT grade, section, academic_year FROM groups WHERE id=?", (student["group_id"] if student else None,)).fetchone() if student and student["group_id"] else None
        for class_id in class_ids:
            connection.execute("""
                INSERT OR IGNORE INTO student_classes(student_id,class_id)
                SELECT ?,c.id FROM classes c
                JOIN teachers t ON t.id=c.teacher_id
                JOIN teacher_roles tr ON tr.teacher_id=t.id AND tr.role='teacher'
                WHERE c.id=?
                  AND (
                      c.group_id=?
                      OR (
                          c.year=?
                          AND c.grade=?
                          AND (? = '' OR c.section=? OR c.section IS NULL)
                      )
                  )
            """, (student_id, class_id, student["group_id"] if student else None, group["academic_year"] if group else None, group["grade"] or "" if group else "", group["section"] or "" if group else "", group["section"] or "" if group else ""))
    flash("Materias y docentes del estudiante actualizados.", "success")
    return redirect(url_for("students"))


@app.get("/grades/<int:student_id>")
@teacher_required
def grades_shortcut(student_id):
    return redirect(url_for("grades", student_id=student_id))


@app.route("/students/<int:student_id>/grades", methods=["GET", "POST"])
@teacher_required
def grades(student_id):
    teacher_id = session.get("teacher_id")
    # Admin has full emergency/maintenance access; the normal academic
    # editor is the Docente guía. Director and Secretaría remain read-only.
    can_edit_grades = teacher_is_admin(teacher_id) or is_guide_teacher(teacher_id)
    if request.method == "POST" and not can_edit_grades:
        flash("Esta cuenta no puede modificar las notas.", "error")
        return redirect(url_for("grades", student_id=student_id, subject_id=request.form.get("subject_id", type=int)))
    if not teacher_can_access_student(student_id, teacher_id):
        flash("No tienes acceso a este estudiante.", "error")
        return redirect(url_for("students"))
    with db() as connection:
        student = connection.execute("SELECT s.*, g.name AS group_name FROM students s LEFT JOIN groups g ON g.id=s.group_id WHERE s.id=?", (student_id,)).fetchone()
        if not student:
            return "Estudiante no encontrado", 404
        if request.method == "POST" and student["enrollment_status"] == "withdrawn":
            flash("No se pueden registrar nuevas notas a un estudiante dado de baja.", "error")
            return redirect(url_for("grades", student_id=student_id))
        subjects = get_teacher_subjects_for_student(student_id, teacher_id)
        subjects = sorted(subjects, key=lambda row: mined_subject_order(row["name"]))
        selected_subject_id = request.args.get("subject_id", type=int)
        if request.method == "POST":
            selected_subject_id = request.form.get("subject_id", type=int)
        if not subjects and not is_secretary and not teacher_is_admin(teacher_id) and not teacher_is_director(teacher_id):
            flash("Este estudiante no tiene materias asignadas a tu docente mediante una clase.", "error")
            destination = "groups" if is_guide_teacher(teacher_id) else "subjects_view"
            return redirect(url_for(destination))
        if subjects and (selected_subject_id is None or not any(s["id"] == selected_subject_id for s in subjects)):
            selected_subject_id = subjects[0]["id"]
    if request.method == "POST":
        try:
            partial = int(request.form["partial"])
        except (KeyError, TypeError, ValueError):
            flash("Parcial inválido.", "error")
            return redirect(url_for("grades", student_id=student_id, subject_id=selected_subject_id))
        if partial not in PARTIALS:
            flash("Solo existen cuatro parciales.", "error")
            return redirect(url_for("grades", student_id=student_id, subject_id=selected_subject_id))
        subject_id = selected_subject_id
        if not teacher_can_access_subject_for_student(student_id, subject_id, teacher_id):
            flash("No tienes acceso a esta materia para el estudiante.", "error")
            return redirect(url_for("students"))
        if teacher_is_admin(teacher_id):
            authorization = request.form.get("admin_authorization", "")
            change_reason = request.form.get("change_reason", "").strip()
            with db() as connection:
                admin_row = connection.execute("SELECT password FROM teachers WHERE id=?", (teacher_id,)).fetchone()
            if not admin_row or not authorization or not check_password_hash(admin_row["password"], authorization) or not change_reason:
                flash("Para cambios del administrador se requiere la contraseña actual y el motivo del cambio.", "error")
                return redirect(url_for("grades", student_id=student_id, subject_id=subject_id))
        with db() as connection:
            selected_subject = connection.execute("SELECT name FROM subjects WHERE id=?", (subject_id,)).fetchone()
        if selected_subject and selected_subject["name"].strip().lower() == "conducta":
            dimensions = {}
            try:
                with db() as connection:
                    dimensions["attendance"] = attendance_conduct_percent(connection, student_id, partial)
                for key in CONDUCT_DIMENSION_KEYS:
                    raw_value = float(request.form.get(f"conduct_{key}", "0") or 0)
                    if not math.isfinite(raw_value):
                        raise ValueError("Valor no finito")
                    dimensions[key] = min(10, max(0, raw_value))
                dimensions = {key: round(value) for key, value in dimensions.items()}
                conduct_score = min(100, round(dimensions["attendance"] * 0.1 + sum(dimensions[key] for key in CONDUCT_DIMENSION_KEYS)))
            except (TypeError, ValueError):
                conduct_score = None
            conduct_qualitative = qualitative_learning_label(conduct_score) if conduct_score is not None and 0 <= conduct_score <= 100 else ""
            if conduct_score is None or not 0 <= conduct_score <= 100:
                flash("La calificación cuantitativa de conducta debe estar entre 0 y 100.", "error")
            else:
                with db() as connection:
                    connection.execute("""INSERT INTO conduct_evaluations(student_id,partial,quantitative,qualitative,criteria,incidents,observations,dimensions,evaluation_date)
                        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(student_id,partial) DO UPDATE SET quantitative=excluded.quantitative,
                        qualitative=excluded.qualitative,criteria=excluded.criteria,incidents=excluded.incidents,observations=excluded.observations,dimensions=excluded.dimensions,evaluation_date=excluded.evaluation_date""",
                        (student_id, partial, conduct_score, conduct_qualitative, request.form.get("conduct_criteria", "").strip(), request.form.get("conduct_incidents", "").strip(), request.form.get("conduct_observations", "").strip(), json.dumps(dimensions), request.form.get("conduct_date", "").strip()))
                flash(f"{partial_name(partial)} de conducta guardado.", "success")
            return redirect(url_for("grades", student_id=student_id, subject_id=subject_id))
        try:
            values = [float(request.form.get(f"work{i}", 0) or 0) for i in range(1, 7)]
            exam = float(request.form.get("exam", 0) or 0)
            recovery_score = float(request.form.get("recovery_score", 0) or 0)
            attendance = float(request.form.get("attendance", 0) or 0)
        except (TypeError, ValueError):
            flash("Las notas y la asistencia deben ser números válidos.", "error")
            return redirect(url_for("grades", student_id=student_id, subject_id=selected_subject_id))
        values = [round(value) for value in values]
        exam = round(exam)
        recovery_score = round(recovery_score)
        attendance = round(attendance)
        limit_reason = request.form.get("limit_reason", "").strip()
        work_max = 10.0
        exam_max = 40.0
        override_limits = request.form.get("override_limits") == "1" and bool(limit_reason or work_max != 10.0 or exam_max != 40.0)
        if override_limits:
            try:
                work_max = float(request.form.get("work_max", "10"))
                exam_max = float(request.form.get("exam_max", "40"))
            except (TypeError, ValueError):
                work_max = exam_max = 0
            if not limit_reason or not (0 < work_max <= 100) or not (0 < exam_max <= 100):
                flash("Para modificar los límites debes indicar valores válidos y una justificación.", "error")
                return redirect(url_for("grades", student_id=student_id, subject_id=selected_subject_id))
        dates = [request.form.get(f"work{i}_date", "").strip() for i in range(1, 7)]
        recovery_type = request.form.get("recovery_type", "").strip()
        exam_date = request.form.get("exam_date", "").strip()
        recovery_date = request.form.get("recovery_date", "").strip()
        status = request.form.get("status", "En proceso").strip()
        comments = request.form.get("comments", "").strip()
        suggestions = request.form.get("suggestions", "").strip()
        if any(not math.isfinite(value) or value < 0 or value > work_max for value in values) or not math.isfinite(exam) or exam < 0 or exam > exam_max or not math.isfinite(recovery_score) or recovery_score < 0 or recovery_score > 40 or not math.isfinite(attendance) or attendance < 0 or attendance > 100 or status not in ("En proceso", "Entregado", "Cerrado"):
            flash(f"Cada trabajo debe estar entre 0 y {work_max:g}; el examen, entre 0 y {exam_max:g}.", "error")
        elif recovery_type and sum(values) <= 50:
            flash("El rescate o extraordinario requiere un acumulado mayor de 50 puntos.", "error")
        else:
            with db() as connection:
                connection.execute("""INSERT INTO partial_grades(student_id,partial,subject_id,teacher_id,work1,work2,work3,work4,work5,work6,exam,exam_date,recovery_type,recovery_score,recovery_date,status,attendance,comments,suggestions,
                    work1_date,work2_date,work3_date,work4_date,work5_date,work6_date)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(student_id,partial,subject_id) DO UPDATE SET work1=excluded.work1,
                    work2=excluded.work2,work3=excluded.work3,work4=excluded.work4,work5=excluded.work5,
                    work6=excluded.work6,exam=excluded.exam,exam_date=excluded.exam_date,recovery_type=excluded.recovery_type,recovery_score=excluded.recovery_score,recovery_date=excluded.recovery_date,
                    status=excluded.status,attendance=excluded.attendance,comments=excluded.comments,suggestions=excluded.suggestions,
                    work1_date=excluded.work1_date,work2_date=excluded.work2_date,
                    work3_date=excluded.work3_date,work4_date=excluded.work4_date,work5_date=excluded.work5_date,
                    work6_date=excluded.work6_date""",
                    (student_id, partial, subject_id, teacher_id, *values, exam, exam_date, recovery_type, recovery_score, recovery_date, status, attendance, comments, suggestions, *dates))
                audit_details = f"Nota parcial {grade_value({'work1': values[0], 'work2': values[1], 'work3': values[2], 'work4': values[3], 'work5': values[4], 'work6': values[5], 'exam': exam})} (subject_id={subject_id})"
                if teacher_is_admin(teacher_id):
                    audit_details += f" · Motivo admin: {change_reason}"
                if override_limits:
                    audit_details += f" · Límites modificados: trabajos={work_max:g}, examen={exam_max:g} · Motivo: {limit_reason}"
                connection.execute("INSERT INTO grade_audit(student_id,partial,action,details,actor_teacher_id) VALUES(?,?,?,?,?)",
                                   (student_id, partial, "Actualización", audit_details, teacher_id))
            flash(f"{partial_name(partial)} guardado.", "success")
            return redirect(url_for("grades", student_id=student_id, subject_id=subject_id))
    partials, final = subject_summary(student_id, selected_subject_id)
    with db() as connection:
        conduct_evaluations = {}
        for row in connection.execute("SELECT * FROM conduct_evaluations WHERE student_id=? ORDER BY partial", (student_id,)).fetchall():
            item = dict(row)
            # Older/imported records may contain NaN; never expose it to the
            # browser or use it in totals because JSON/JavaScript propagates it.
            try:
                if item.get("quantitative") is not None and not math.isfinite(float(item["quantitative"])):
                    item["quantitative"] = None
            except (TypeError, ValueError):
                item["quantitative"] = None
            try:
                item["dimensions"] = json.loads(item.get("dimensions") or "{}")
            except (TypeError, ValueError):
                item["dimensions"] = {}
            conduct_evaluations[row["partial"]] = item
        history = connection.execute("""
            SELECT ga.*, t.name AS actor_name
            FROM grade_audit ga LEFT JOIN teachers t ON t.id=ga.actor_teacher_id
            WHERE ga.student_id=? ORDER BY ga.created_at DESC, ga.id DESC LIMIT 30
        """, (student_id,)).fetchall()
    selected_subject_name = next((row["name"] for row in subjects if row["id"] == selected_subject_id), "")
    # Conducta is stored separately from partial_grades.  Its four partial
    # scores must still drive the summary shown in the grade-entry screen.
    display_final = final
    if selected_subject_name.strip().casefold() == "conducta":
        display_final = round(sum(float(conduct_evaluations.get(p, {}).get("quantitative") or 0) for p in PARTIALS), 2)
    attendance_percent = {}
    with db() as connection:
        for p in range(1, 5):
            attendance_percent[p] = round(attendance_conduct_percent(connection, student_id, p))
    selected_overview_partial = request.args.get("overview_partial", type=int) or 0
    with db() as connection:
        overview_rows = connection.execute("""SELECT s.name AS subject_name, pg.partial,
            ROUND(COALESCE(pg.work1,0)+COALESCE(pg.work2,0)+COALESCE(pg.work3,0)+COALESCE(pg.work4,0)+COALESCE(pg.work5,0)+COALESCE(pg.work6,0)+COALESCE(pg.exam,0),2) AS score
            FROM partial_grades pg JOIN subjects s ON s.id=pg.subject_id
            WHERE pg.student_id=? ORDER BY s.name, pg.partial""", (student_id,)).fetchall()
        overview_conduct = connection.execute("SELECT partial,quantitative AS score FROM conduct_evaluations WHERE student_id=?", (student_id,)).fetchall()
    overview = {}
    for row in overview_rows:
        overview.setdefault(row["subject_name"], {})[row["partial"]] = float(row["score"] or 0)
    if overview_conduct:
        overview["Conducta"] = {row["partial"]: float(row["score"] or 0) for row in overview_conduct}
    overview_table = []
    for subject_name, values in sorted(overview.items()):
        selected = [values.get(selected_overview_partial)] if selected_overview_partial else [values.get(p) for p in PARTIALS]
        selected = [v for v in selected if v is not None]
        overview_table.append({"name": subject_name, "values": [values.get(p) for p in PARTIALS], "average": round(sum(selected) / len(selected), 2) if selected else None})
    overview_values = [row["average"] for row in overview_table if row["average"] is not None]
    overview_average = round(sum(overview_values) / len(overview_values), 2) if overview_values else 0
    return render_template("grades.html", student=student, partials=partials, final=display_final, conduct_evaluations=conduct_evaluations, attendance_percent=attendance_percent, history=history, subjects=subjects, current_subject_id=selected_subject_id, selected_subject_name=selected_subject_name, is_conduct=selected_subject_name.strip().lower() == "conducta", is_guide=is_guide_teacher(teacher_id), is_admin=teacher_is_admin(teacher_id), is_director=teacher_is_director(teacher_id), is_secretary=teacher_is_secretary(teacher_id), can_edit_grades=can_edit_grades, overview_table=overview_table, overview_average=overview_average, selected_overview_partial=selected_overview_partial)


@app.post("/students/<int:student_id>/profile")
@teacher_required
def update_profile(student_id):
    teacher_id = session.get("teacher_id")
    can_update_conduct = (
        teacher_is_admin(teacher_id)
        or teacher_is_director(teacher_id)
        or (
            is_guide_teacher(teacher_id)
            and teacher_can_access_student(student_id, teacher_id)
        )
    )
    if not can_update_conduct:
        flash("Solo el director, administrador o docente guía responsable pueden modificar la conducta.", "error")
        return redirect(url_for("grades", student_id=student_id))
    try:
        conduct_score = float(request.form.get("conduct_score", ""))
    except (TypeError, ValueError):
        conduct_score = None
    if conduct_score is None or conduct_score < 0 or conduct_score > 100:
        flash("La nota de conducta debe estar entre 0 y 100.", "error")
        return redirect(url_for("grades", student_id=student_id))
    conduct_criteria = request.form.get("conduct_criteria", "").strip()
    conduct_incidents = request.form.get("conduct_incidents", "").strip()
    observations = request.form.get("observations", "").strip()
    try:
        conduct_partial = int(request.form.get("conduct_partial", "1"))
    except (TypeError, ValueError):
        conduct_partial = 0
    if conduct_partial not in range(1, 5):
        flash("Selecciona un parcial válido para la conducta.", "error")
        return redirect(url_for("grades", student_id=student_id))
    with db() as connection:
        exists = connection.execute("SELECT 1 FROM students WHERE id=?", (student_id,)).fetchone()
        if not exists:
            flash("Estudiante no encontrado.", "error")
            return redirect(url_for("students"))
        connection.execute("""UPDATE students
                           SET conduct=?, conduct_score=?, conduct_criteria=?, conduct_incidents=?, observations=?
                           WHERE id=?""",
                           (f"{conduct_score:.2f}", conduct_score, conduct_criteria, conduct_incidents, observations, student_id))
        connection.execute("""INSERT INTO conduct_evaluations(student_id,partial,quantitative,qualitative,criteria,incidents,observations)
                           VALUES(?,?,?,?,?,?,?)
                           ON CONFLICT(student_id,partial) DO UPDATE SET quantitative=excluded.quantitative,
                           qualitative=excluded.qualitative,criteria=excluded.criteria,incidents=excluded.incidents,
                           observations=excluded.observations""",
                           (student_id, conduct_partial, conduct_score, request.form.get("conduct_qualitative", "").strip(), conduct_criteria, conduct_incidents, observations))
    flash("Conducta y observaciones guardadas.", "success")
    return redirect(url_for("grades", student_id=student_id))


@app.post("/students/<int:student_id>/grades/<int:partial>/delete")
@teacher_required
def delete_partial_grade(student_id, partial):
    teacher_id = session.get("teacher_id")
    if get_teacher_role(teacher_id) not in ("teacher", "guide") and not teacher_is_admin(teacher_id):
        flash("Esta cuenta no puede eliminar registros de notas.", "error")
        return redirect(url_for("grades", student_id=student_id))
    subject_id = request.form.get("subject_id", type=int)
    if partial not in PARTIALS:
        flash("Solo existen cuatro parciales.", "error")
        return redirect(url_for("grades", student_id=student_id))
    if not teacher_can_access_student(student_id):
        flash("Estudiante no encontrado.", "error")
        return redirect(url_for("students"))
    if subject_id is None or not teacher_can_access_subject_for_student(student_id, subject_id):
        flash("Materia no especificada para la eliminación.", "error")
        return redirect(url_for("grades", student_id=student_id))
    with db() as connection:
        connection.execute("DELETE FROM partial_grades WHERE student_id=? AND partial=? AND subject_id=?", (student_id, partial, subject_id))
        connection.execute("INSERT INTO grade_audit(student_id,partial,action,details,actor_teacher_id) VALUES(?,?,?,?,?)",
                           (student_id, partial, "Eliminación", f"Registro del parcial eliminado para la materia {subject_id}", session.get("teacher_id")))
    flash(f"{partial_name(partial)} eliminado. Puedes volver a registrarlo.", "success")
    return redirect(url_for("grades", student_id=student_id, subject_id=subject_id))


@app.route("/settings", methods=["GET", "POST"])
@admin_required
def config():
    if request.method == "POST":
        name, group, password, criteria, school = (request.form.get(key, "").strip() for key in ("teacher_name", "group_name", "password", "evaluation_criteria", "school_name"))
        theme = request.form.get("theme", "light").strip().lower()
        if theme not in ("light", "dark"):
            theme = "light"
        logo = request.files.get("logo")
        logo_filename = None
        if logo and logo.filename:
            extension = os.path.splitext(secure_filename(logo.filename))[1].lower()
            if extension not in (".png", ".jpg", ".jpeg"):
                flash("El logo debe ser PNG o JPG.", "error")
                return redirect(url_for("config"))
            os.makedirs(UPLOAD_DIR, exist_ok=True)
            logo_filename = f"school-logo{extension}"
            logo.save(os.path.join(UPLOAD_DIR, logo_filename))
        teacher_id = session.get("teacher_id")
        with db() as connection:
            # update teacher password if provided
            if password and teacher_id:
                connection.execute("UPDATE teachers SET password=? WHERE id=?", (generate_password_hash(password), teacher_id))
            # upsert teacher_settings for this teacher
            existing = connection.execute("SELECT 1 FROM teacher_settings WHERE teacher_id=?", (teacher_id,)).fetchone()
            if existing:
                query = "UPDATE teacher_settings SET teacher_name=?,group_name=?,evaluation_criteria=?,school_name=?,theme=?"
                params = [name or "Docente", group or "Grupo", criteria, school or "Colegio", theme]
                if logo_filename:
                    query += ",logo_filename=?"
                    params.append(logo_filename)
                query += " WHERE teacher_id=?"
                params.append(teacher_id)
                connection.execute(query, params)
            else:
                connection.execute("INSERT INTO teacher_settings(teacher_id,teacher_name,group_name,evaluation_criteria,school_name,logo_filename,theme) VALUES(?,?,?,?,?,?,?)",
                                   (teacher_id, name or "Docente", group or "Grupo", criteria, school or "Colegio", logo_filename or "", theme))
        flash("Configuración actualizada.", "success")
        return redirect(url_for("config"))
    return render_template("settings.html", current=settings())


@app.post("/theme-toggle")
@teacher_required
def theme_toggle():
    theme = request.form.get("theme", "light").strip().lower()
    if theme not in ("light", "dark"):
        theme = "light"
    with db() as connection:
        teacher_id = session.get("teacher_id")
        updated = connection.execute("UPDATE teacher_settings SET theme=? WHERE teacher_id=?", (theme, teacher_id)).rowcount
        if not updated:
            teacher = connection.execute("SELECT name FROM teachers WHERE id=?", (teacher_id,)).fetchone()
            connection.execute("INSERT INTO teacher_settings(teacher_id,teacher_name,group_name,evaluation_criteria,school_name,logo_filename,theme) VALUES(?,?,?,?,?,?,?)", (teacher_id, teacher["name"] if teacher else "Docente", "Grupo", "", "Colegio", "", theme))
    return redirect(request.referrer or url_for("index"))


@app.get("/school-logo")
def school_logo():
    current = settings()
    filename = current["logo_filename"] if current else ""
    path = os.path.join(UPLOAD_DIR, filename) if filename else ""
    if not path or not os.path.isfile(path):
        return "", 404
    return send_file(path)


@app.get("/uploaded/<filename>")
@teacher_required
def uploaded_file(filename):
    safe_name = os.path.basename(filename)
    path = os.path.join(UPLOAD_DIR, safe_name)
    if not os.path.isfile(path):
        return "", 404
    return send_file(path)


@app.route("/teachers", methods=["GET", "POST"])
@admin_required
@workflow_required(0, 1)
@onboarding_accounts_required
def teachers_view():
    sync_approved_subjects()
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        first_name = request.form.get("first_name", "").strip()
        last_name = request.form.get("last_name", "").strip()
        hire_date = request.form.get("hire_date", "").strip()
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "").strip()
        employment_status = request.form.get("employment_status", "Activo").strip() or "Activo"
        status_start_date = request.form.get("status_start_date", hire_date).strip()
        status_end_date = request.form.get("status_end_date", "").strip()
        reentry_date = request.form.get("reentry_date", "").strip()
        employment_reason = request.form.get("employment_reason", "").strip()
        role = request.form.get("role", "guide")
        account_type = request.form.get("account_type", "Docente").strip() or "Docente"
        teaching_level = clean_choice(request.form.get("teaching_level", ""), TEACHER_LEVEL_OPTIONS, "Primaria")
        is_director_account = account_type == "Director" or role == "director"
        is_secretary_account = account_type in ("Secretaría", "secretary") or role == "secretary"
        if is_director_account:
            with db() as connection:
                director = connection.execute(
                    """SELECT t.* FROM teachers t JOIN teacher_roles r ON r.teacher_id=t.id
                       WHERE r.role='director' ORDER BY t.id LIMIT 1""",
                ).fetchone()
                if not director and (not first_name or not last_name or not hire_date or not password):
                    flash("Nombres, apellidos, fecha de ingreso y contraseña son obligatorios para crear Director.", "error")
                elif not director:
                    final_name = " ".join((first_name, last_name))
                    cursor = connection.execute("""
                        INSERT INTO teachers(name,email,password,first_name,last_name,hire_date,
                            employment_status,status_start_date,status_end_date,reentry_date,
                            account_type,is_admin)
                        VALUES(?,?,?,?,?,?,?,?,?,?, 'Director',0)
                    """, (final_name, email, generate_password_hash(password), first_name, last_name,
                          hire_date, employment_status, status_start_date, status_end_date, reentry_date))
                    director_id = cursor.lastrowid
                    connection.execute("INSERT INTO teacher_roles(teacher_id,role) VALUES(?, 'director')", (director_id,))
                    connection.execute("INSERT OR IGNORE INTO teacher_capabilities(teacher_id,capability) VALUES(?, 'director')", (director_id,))
                    flash("Cuenta fija de Director creada.", "success")
                elif not hire_date:
                    flash("La fecha de ingreso es obligatoria.", "error")
                else:
                    # The account is fixed, but the Director's name may be
                    # updated by Admin/Soporte.
                    final_name = " ".join((first_name, last_name))
                    director_employment_status = request.form.get(
                        "employment_status", director["employment_status"] or "Activo",
                    ).strip() or "Activo"
                    director_status_start = request.form.get(
                        "status_start_date", director["status_start_date"] or hire_date,
                    ).strip()
                    director_status_end = request.form.get(
                        "status_end_date", director["status_end_date"] or "",
                    ).strip()
                    director_reentry = request.form.get(
                        "reentry_date", director["reentry_date"] or "",
                    ).strip()
                    connection.execute("""
                        UPDATE teachers
                        SET name=?, first_name=?, last_name=?, hire_date=?, account_type='Director',
                            employment_status=?, status_start_date=?, status_end_date=?, reentry_date=?
                        WHERE id=?
                    """, (final_name, first_name, last_name, hire_date, director_employment_status,
                          director_status_start, director_status_end, director_reentry, director["id"]))
                    if password:
                        connection.execute(
                            "UPDATE teachers SET password=? WHERE id=?",
                            (generate_password_hash(password), director["id"]),
                        )
                    connection.execute(
                        "INSERT INTO teacher_roles(teacher_id,role) VALUES(?, 'director') "
                        "ON CONFLICT(teacher_id) DO UPDATE SET role='director'",
                        (director["id"],),
                    )
                    if (director_employment_status, director_status_start, director_status_end, director_reentry) != (
                        director["employment_status"] or "Activo", director["status_start_date"] or "",
                        director["status_end_date"] or "", director["reentry_date"] or "",
                    ):
                        connection.execute(
                            "INSERT INTO teacher_employment_history(teacher_id,previous_status,new_status,start_date,end_date,reentry_date,reason,changed_by) VALUES(?,?,?,?,?,?,?,?)",
                            (director["id"], director["employment_status"] or "Activo", director_employment_status,
                             director_status_start, director_status_end, director_reentry, employment_reason,
                             session.get("teacher_id")),
                        )
                    if final_name != director["name"]:
                        connection.execute(
                            "INSERT INTO teacher_history(teacher_id,action,previous_name,new_name,reason,changed_by) VALUES(?,?,?,?,?,?)",
                            (director["id"], "Actualización de datos del Director", director["name"],
                             final_name, "Actualización de cuenta fija", session.get("teacher_id")),
                        )
                    flash("Datos de la cuenta fija de Director actualizados.", "success")
            return redirect(url_for("teachers_view", onboarding=1))
        if is_secretary_account:
            with db() as connection:
                existing_secretary = connection.execute(
                    "SELECT id FROM teachers t JOIN teacher_roles r ON r.teacher_id=t.id "
                    "WHERE t.is_admin=0 AND r.role='secretary' LIMIT 1",
                ).fetchone()
                if existing_secretary:
                    flash("La cuenta fija de Secretaría ya existe. Actualiza sus datos desde Editar.", "error")
                elif not first_name or not last_name or not hire_date or not password:
                    flash("Nombres, apellidos, fecha de ingreso y contraseña son obligatorios para crear Secretaría.", "error")
                else:
                    final_name = " ".join((first_name, last_name))
                    cursor = connection.execute("""
                        INSERT INTO teachers(name,email,password,first_name,last_name,hire_date,
                            employment_status,status_start_date,status_end_date,reentry_date,
                            account_type,is_admin)
                        VALUES(?,?,?,?,?,?,?,?,?,?, 'Secretaría',0)
                    """, (final_name, email, generate_password_hash(password), first_name, last_name,
                          hire_date, employment_status, status_start_date, status_end_date, reentry_date))
                    secretary_id = cursor.lastrowid
                    connection.execute("INSERT INTO teacher_roles(teacher_id,role) VALUES(?, 'secretary')", (secretary_id,))
                    connection.execute("INSERT OR IGNORE INTO teacher_capabilities(teacher_id,capability) VALUES(?, 'secretary')", (secretary_id,))
                    flash("Cuenta fija de Secretaría creada. Los datos laborales podrán actualizarse desde Editar.", "success")
            return redirect(url_for("teachers_view", onboarding=1))
        if is_director_account:
            role = "guide"
            account_type = "Director"
        elif account_type == "Secretaría":
            role = "guide"
            account_type = "Docente"
        else:
            # En la arquitectura actual todo docente es docente guía.
            role = "guide"
            account_type = "Docente"
        group_ids = [int(value) for value in request.form.getlist("group_id") if value.isdigit()]
        subject_ids = list(dict.fromkeys(
            int(value) for value in request.form.getlist("subject_id") if value.isdigit()
        ))
        new_subject_name = request.form.get("new_subject_name", "").strip()
        teacher_grades = [value.strip() for value in request.form.getlist("teacher_grade") if value.strip()]
        teacher_sections = [value.strip().upper() for value in request.form.getlist("teacher_section") if value.strip()]
        guide_grade = request.form.get("guide_grade", "").strip()
        guide_section = request.form.get("guide_section", "").strip().upper()
        guide_year = request.form.get("guide_year", type=int)
        with db() as state_connection:
            active_subject_ids = {
                row["id"] for row in state_connection.execute("""
                    SELECT s.id FROM subjects s
                    JOIN subject_catalog sc ON sc.name=s.name COLLATE NOCASE AND sc.active=1
                """).fetchall()
            }
        if not name or not password:
            flash("Nombre y contraseña son obligatorios para crear un docente guía.", "error")
        elif not set(subject_ids).issubset(active_subject_ids):
            flash("Selecciona únicamente materias activas del catálogo.", "error")
        elif active_subject_ids and not subject_ids and not is_primary_grade(guide_grade):
            flash("Selecciona al menos una materia para el docente guía.", "error")
        else:
            with db() as connection:
                try:
                    if is_primary_grade(guide_grade) and not subject_ids:
                        subject_ids = sorted(active_subject_ids)
                    cursor = connection.execute("INSERT INTO teachers(name,email,password,grade,section,academic_year,first_name,last_name,hire_date,employment_status,status_start_date,status_end_date,reentry_date,account_type,teaching_level,is_admin) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                                (name, email, generate_password_hash(password), guide_grade, guide_section, guide_year, first_name, last_name, hire_date, employment_status, status_start_date, status_end_date, reentry_date, "Docente", teaching_level, 0))
                    new_teacher_id = cursor.lastrowid
                    connection.execute("INSERT INTO teacher_roles(teacher_id,role) VALUES(?, 'guide')", (new_teacher_id,))
                    connection.execute("INSERT OR IGNORE INTO teacher_capabilities(teacher_id,capability) VALUES(?, 'guide')", (new_teacher_id,))
                    connection.executemany(
                        "INSERT INTO assignments(teacher_id,subject_id) VALUES(?,?)",
                        [(new_teacher_id, subject_id) for subject_id in subject_ids],
                    )
                    flash("Cuenta de docente guía creada con las materias seleccionadas.", "success")
                except sqlite3.IntegrityError:
                    flash("No se pudo crear el docente guía (posible duplicado).", "error")
        return redirect(url_for("teachers_view"))
    with db() as connection:
        rows = connection.execute("""
            SELECT t.id,t.name,t.email,t.created_at,t.is_admin,t.hire_date,t.employment_status,
            CASE WHEN t.is_admin=1 THEN 'admin_support' ELSE COALESCE(r.role,'teacher') END AS role
            FROM teachers t LEFT JOIN teacher_roles r ON r.teacher_id=t.id ORDER BY t.id
        """).fetchall()
        secretary_exists = connection.execute("""
            SELECT 1 FROM teachers t JOIN teacher_roles r ON r.teacher_id=t.id
            WHERE t.is_admin=0 AND r.role='secretary' LIMIT 1
        """).fetchone() is not None
        director_exists = connection.execute("""
            SELECT 1 FROM teachers t JOIN teacher_roles r ON r.teacher_id=t.id
            WHERE t.is_admin=0 AND r.role='director' LIMIT 1
        """).fetchone() is not None
        subjects = connection.execute("""
            SELECT s.id,s.name,s.grade,s.year FROM subjects s
            JOIN subject_catalog sc ON sc.name=s.name COLLATE NOCASE AND sc.active=1
            ORDER BY s.name
        """).fetchall()
    return render_template("teachers.html", teachers=rows, subjects=subjects, secretary_exists=secretary_exists, director_exists=director_exists, grade_options=GRADE_OPTIONS)


@app.route("/teachers/<int:teacher_id>/delete", methods=["POST"])
@admin_required
@onboarding_accounts_required
def delete_teacher(teacher_id):
    current = session.get("teacher_id")
    with db() as connection:
        total = connection.execute("SELECT COUNT(*) AS n FROM teachers").fetchone()["n"]
        if total <= 1:
            flash("No se puede eliminar al único docente registrado.", "error")
            return redirect(url_for("teachers_view"))
        if teacher_id == current:
            flash("No puedes eliminar la sesión docente actual.", "error")
            return redirect(url_for("teachers_view"))
        fixed_account = connection.execute(
            """
            SELECT 1
            FROM teachers t
            LEFT JOIN teacher_roles r ON r.teacher_id=t.id
            WHERE t.id=? AND (t.is_admin=1 OR r.role IN ('director', 'secretary'))
            LIMIT 1
            """,
            (teacher_id,),
        ).fetchone()
        if fixed_account:
            flash("Las cuentas fijas de Director y Secretaría no se pueden eliminar.", "error")
            return redirect(url_for("teachers_view"))
        create_database_backup("antes-de-eliminar-docente")
        connection.execute("DELETE FROM teachers WHERE id=?", (teacher_id,))
        # also remove settings and reassign groups/students if any
        connection.execute("DELETE FROM teacher_settings WHERE teacher_id=?", (teacher_id,))
        connection.execute("UPDATE groups SET teacher_id=? WHERE teacher_id=?", (current, teacher_id))
        connection.execute("UPDATE students SET teacher_id=? WHERE teacher_id=?", (current, teacher_id))
    flash("Docente eliminado.", "success")
    return redirect(url_for("teachers_view"))


@app.route("/teachers/<int:teacher_id>/edit", methods=["GET", "POST"])
@admin_required
@onboarding_accounts_required
def edit_teacher(teacher_id):
    with db() as connection:
        teacher = connection.execute("""
            SELECT t.*,COALESCE(r.role,'teacher') AS role
            FROM teachers t LEFT JOIN teacher_roles r ON r.teacher_id=t.id WHERE t.id=?
        """, (teacher_id,)).fetchone()
        if not teacher:
            flash("Docente no encontrado.", "error")
            return redirect(url_for("teachers_view"))
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip()
            password = request.form.get("password", "").strip()
            teaching_level = clean_choice(request.form.get("teaching_level", teacher["teaching_level"] or ""), TEACHER_LEVEL_OPTIONS, "Primaria")
            teacher_grade = request.form.get("teacher_grade", "").strip()
            teacher_section = request.form.get("teacher_section", "").strip().upper()
            teacher_year = request.form.get("teacher_year", type=int)
            assigned_subject_ids = list(dict.fromkeys(
                int(value) for value in request.form.getlist("subject_id") if value.isdigit()
            ))
            employment_status = request.form.get("employment_status", teacher["employment_status"] or "Activo").strip()
            status_start_date = request.form.get("status_start_date", teacher["status_start_date"] or "").strip()
            status_end_date = request.form.get("status_end_date", teacher["status_end_date"] or "").strip()
            reentry_date = request.form.get("reentry_date", teacher["reentry_date"] or "").strip()
            employment_reason = request.form.get("employment_reason", "").strip()
            change_reason = request.form.get("change_reason", "").strip()
            if teacher["is_admin"] or teacher["role"] == "admin_support":
                role = "admin_support"
            elif teacher["role"] == "director":
                role = "director"
            elif request.form.get("role") == "secretary":
                role = "secretary"
            else:
                role = "guide"
            if role not in ("guide", "secretary", "director", "admin_support"):
                flash("Tipo de docente inválido.", "error")
                return redirect(url_for("teachers_view"))
            if role == "secretary":
                existing = connection.execute("SELECT COUNT(*) AS n FROM teachers t JOIN teacher_roles r ON r.teacher_id=t.id WHERE t.is_admin=0 AND r.role='secretary' AND t.id<>?", (teacher_id,)).fetchone()["n"]
                if existing:
                    flash("Solo puede existir una cuenta fija de Secretaría.", "error")
                    return redirect(url_for("teachers_view"))
            if teacher["role"] == "guide" and role != "guide":
                remaining_guides = connection.execute("SELECT COUNT(*) AS n FROM teacher_roles WHERE role='guide' AND teacher_id<>?", (teacher_id,)).fetchone()["n"]
                if remaining_guides == 0:
                    flash("Debe existir al menos un docente guía.", "error")
                    return redirect(url_for("teachers_view"))
            first_name = request.form.get("first_name", teacher["first_name"] or "").strip()
            last_name = request.form.get("last_name", teacher["last_name"] or "").strip()
            hire_date = request.form.get("hire_date", teacher["hire_date"] or "").strip()
            if teacher["role"] == "director":
                first_name = teacher["first_name"] or ""
                last_name = teacher["last_name"] or ""
                final_name = teacher["name"]
            elif role in ("director", "secretary") and first_name and last_name:
                final_name = " ".join((first_name, last_name))
            else:
                final_name = name or teacher["name"]
            account_type = (
                "Admin / Soporte" if role == "admin_support"
                else "Director" if role == "director"
                else "Secretaría" if role == "secretary"
                else "Docente"
            )
            active_subject_ids = {
                row["id"] for row in connection.execute("""
                    SELECT s.id FROM subjects s
                    JOIN subject_catalog sc ON sc.name=s.name COLLATE NOCASE AND sc.active=1
                """).fetchall()
            }
            if role in ("guide", "teacher") and (
                not set(assigned_subject_ids).issubset(active_subject_ids)
                or (
                    role == "guide"
                    and active_subject_ids
                    and not assigned_subject_ids
                    and not is_primary_grade(teacher_grade)
                )
            ):
                flash("Revisa la selección de materias activas para este docente.", "error")
                return redirect(url_for("edit_teacher", teacher_id=teacher_id))
            if password:
                connection.execute("""
                    UPDATE teachers SET name=?,email=?,password=?,grade=?,section=?,academic_year=?,
                        employment_status=?,status_start_date=?,status_end_date=?,reentry_date=?,
                        first_name=?,last_name=?,hire_date=?,account_type=? WHERE id=?
                """, (final_name, email or teacher["email"], generate_password_hash(password), teacher_grade,
                      teacher_section, teacher_year, employment_status, status_start_date, status_end_date,
                      reentry_date, first_name, last_name, hire_date, account_type, teacher_id))
            else:
                connection.execute("""
                    UPDATE teachers SET name=?,email=?,grade=?,section=?,academic_year=?,
                        employment_status=?,status_start_date=?,status_end_date=?,reentry_date=?,
                        first_name=?,last_name=?,hire_date=?,account_type=?,teaching_level=? WHERE id=?
                """, (final_name, email or teacher["email"], teacher_grade, teacher_section, teacher_year,
                      employment_status, status_start_date, status_end_date, reentry_date, first_name,
                      last_name, hire_date, account_type, teaching_level, teacher_id))
            if (employment_status, status_start_date, status_end_date, reentry_date) != (
                teacher["employment_status"] or "Activo", teacher["status_start_date"] or "",
                teacher["status_end_date"] or "", teacher["reentry_date"] or "",
            ):
                connection.execute("INSERT INTO teacher_employment_history(teacher_id,previous_status,new_status,start_date,end_date,reentry_date,reason,changed_by) VALUES(?,?,?,?,?,?,?,?)", (teacher_id, teacher["employment_status"] or "Activo", employment_status, status_start_date, status_end_date, reentry_date, employment_reason, session.get("teacher_id")))
            if final_name != teacher["name"]:
                connection.execute("INSERT INTO teacher_history(teacher_id,action,previous_name,new_name,reason,changed_by) VALUES(?,?,?,?,?,?)", (teacher_id, "Sustitución o actualización de nombre", teacher["name"], final_name, change_reason or "Cambio registrado por administración", session.get("teacher_id")))
            connection.execute("INSERT INTO teacher_roles(teacher_id,role) VALUES(?,?) ON CONFLICT(teacher_id) DO UPDATE SET role=excluded.role", (teacher_id, role))
            connection.execute("DELETE FROM teacher_capabilities WHERE teacher_id=? AND capability IN ('guide','teacher','director','secretary')", (teacher_id,))
            connection.execute("INSERT OR IGNORE INTO teacher_capabilities(teacher_id,capability) VALUES(?,?)", (teacher_id, role))
            if role in ("guide", "teacher"):
                if role == "guide" and is_primary_grade(teacher_grade) and not assigned_subject_ids:
                    assigned_subject_ids = sorted(active_subject_ids)
                connection.execute("DELETE FROM assignments WHERE teacher_id=?", (teacher_id,))
                connection.executemany(
                    "INSERT INTO assignments(teacher_id,subject_id) VALUES(?,?)",
                    [(teacher_id, subject_id) for subject_id in assigned_subject_ids],
                )
            flash("Datos de la cuenta actualizados.", "success")
            return redirect(url_for("teachers_view"))
    history = connection.execute("SELECT h.*, t.name AS changed_by_name FROM teacher_history h LEFT JOIN teachers t ON t.id=h.changed_by WHERE h.teacher_id=? ORDER BY h.created_at DESC, h.id DESC", (teacher_id,)).fetchall()
    employment_history = connection.execute("SELECT h.*, t.name AS changed_by_name FROM teacher_employment_history h LEFT JOIN teachers t ON t.id=h.changed_by WHERE h.teacher_id=? ORDER BY h.created_at DESC, h.id DESC", (teacher_id,)).fetchall()
    subjects = connection.execute("""
        SELECT s.id,s.name,s.grade,s.year FROM subjects s
        JOIN subject_catalog sc ON sc.name=s.name COLLATE NOCASE AND sc.active=1
        ORDER BY s.name
    """).fetchall()
    assigned_subject_ids = {
        row["subject_id"] for row in connection.execute(
            "SELECT subject_id FROM assignments WHERE teacher_id=?",
            (teacher_id,),
        ).fetchall()
    }
    if teacher["role"] == "guide" and not assigned_subject_ids and is_primary_grade(teacher["grade"]):
        assigned_subject_ids = {subject["id"] for subject in subjects}
    return render_template("teachers_edit.html", teacher=teacher, history=history, employment_history=employment_history, subjects=subjects, assigned_subject_ids=assigned_subject_ids)


@app.get("/export.xlsx")
@teacher_required
def export_xlsx():
    teacher_id = session.get("teacher_id")
    can_export_all = (teacher_is_admin(teacher_id) or teacher_is_director(teacher_id)
                      or teacher_is_secretary(teacher_id))
    if not (can_export_all or is_guide_teacher(teacher_id)):
        flash("Esta cuenta no tiene permiso para exportar datos.", "error")
        return redirect(url_for("index"))
    workbook = Workbook()
    students_sheet = workbook.active
    students_sheet.title = "Estudiantes"
    students_sheet.append(["Código", "Nombre", "Materia", "Grupo", "Sección", "Conducta", "Observaciones"])
    with db() as connection:
        student_query = """
            SELECT s.*, g.name AS group_name FROM students s
            LEFT JOIN groups g ON g.id=s.group_id
            {scope}
            ORDER BY s.name
        """
        grade_query = """
            SELECT s.code, pg.* FROM partial_grades pg
            JOIN students s ON s.id=pg.student_id
            LEFT JOIN groups g ON g.id=s.group_id
            {scope}
            ORDER BY s.name, pg.partial
        """
        scope = "" if can_export_all else "WHERE g.teacher_id=? OR (s.group_id IS NULL AND s.teacher_id=?)"
        params = () if can_export_all else (teacher_id, teacher_id)
        students = connection.execute(student_query.format(scope=scope), params).fetchall()
        grades = connection.execute(grade_query.format(scope=scope), params).fetchall()
    for student in students:
        students_sheet.append([student["code"], student["name"], student["subject"], student["group_name"] or "", student["section"], student["conduct"], student["observations"]])
    grades_sheet = workbook.create_sheet("Notas")
    grades_sheet.append(["Código", "Parcial"] + [item for i in range(1, 7) for item in (f"Trabajo {i}", f"Fecha trabajo {i}")] + ["Acumulado", "Examen", "Fecha examen", "Tipo recuperación", "Nota recuperación", "Fecha recuperación", "Estado", "Asistencia", "Observación"])
    for row in grades:
        values = [row["code"], row["partial"]]
        values += [item for i in range(1, 7) for item in (row[f"work{i}"], row[f"work{i}_date"] or "")]
        values += [accumulated_value(row), row["exam"], row["exam_date"] or "", row["recovery_type"] or "", row["recovery_score"] or 0, row["recovery_date"] or "", row["status"] or "En proceso", row["attendance"] or 0, row["comments"] or ""]
        grades_sheet.append(values)

    # Exportar también las tablas nuevas del expediente. Antes solo se
    # incluían estudiantes y partial_grades, por lo que asistencia, conducta
    # y matrícula por asignatura quedaban fuera del respaldo Excel.
    with db() as connection:
        extra_queries = {
            "Asistencia": ("""
                SELECT s.code AS codigo, s.name AS estudiante, g.name AS grupo,
                       ar.partial AS parcial, ar.attendance_date AS fecha,
                       ar.status AS estado, ar.observation AS observacion,
                       t.name AS registrado_por
                FROM attendance_records ar
                JOIN students s ON s.id=ar.student_id
                LEFT JOIN groups g ON g.id=ar.group_id
                LEFT JOIN teachers t ON t.id=ar.recorded_by
                {scope} ORDER BY s.name, ar.attendance_date, ar.partial
            """, "attendance"),
            "Conducta": ("""
                SELECT s.code AS codigo, s.name AS estudiante, g.name AS grupo,
                       ce.partial AS parcial, ce.quantitative AS cuantitativa,
                       ce.qualitative AS cualitativa, ce.criteria AS criterios,
                       ce.incidents AS incidentes, ce.observations AS observaciones,
                       ce.evaluation_date AS fecha
                FROM conduct_evaluations ce
                JOIN students s ON s.id=ce.student_id
                LEFT JOIN groups g ON g.id=s.group_id
                {scope} ORDER BY s.name, ce.partial
            """, "conduct"),
            "Matrículas": ("""
                SELECT s.code AS codigo, s.name AS estudiante, g.name AS grupo,
                       c.name AS clase, sub.name AS materia, c.section AS seccion,
                       t.name AS docente
                FROM student_classes sc
                JOIN students s ON s.id=sc.student_id
                JOIN classes c ON c.id=sc.class_id
                JOIN subjects sub ON sub.id=c.subject_id
                LEFT JOIN groups g ON g.id=s.group_id
                LEFT JOIN teachers t ON t.id=c.teacher_id
                {scope} ORDER BY s.name, sub.name
            """, "enrollment"),
        }
        for title, (query, _) in extra_queries.items():
            sheet = workbook.create_sheet(title)
            rows = connection.execute(query.format(scope=scope), params).fetchall()
            if rows:
                sheet.append(list(rows[0].keys()))
                for row in rows:
                    sheet.append([row[key] for key in row.keys()])
    config_sheet = workbook.create_sheet("Configuración")
    current = settings()
    config_sheet.append(["Campo", "Valor"])
    for key in ("school_name", "teacher_name", "group_name", "evaluation_criteria"):
        config_sheet.append([key, current[key]])
    if teacher_is_admin(teacher_id):
        # This is a separate connection because the main read-only scope above
        # ends before the administrator-only sheets are built.
        with db() as connection:
            for title, query in {
                "Usuarios": "SELECT id,name,email,account_type,is_admin,employment_status FROM teachers ORDER BY name",
                "Grupos": "SELECT id,name,grade,section,academic_year,teacher_id FROM groups ORDER BY name",
                "Materias": "SELECT id,name,grade,year,created_by,created_at FROM subjects ORDER BY name",
                "Clases": "SELECT id,name,subject_id,grade,year,section,group_id,teacher_id FROM classes ORDER BY name",
                "Auditoría": "SELECT * FROM grade_audit ORDER BY created_at DESC",
            }.items():
                sheet = workbook.create_sheet(title)
                rows = connection.execute(query).fetchall()
                if rows:
                    sheet.append(list(rows[0].keys()))
                    for row in rows:
                        sheet.append([row[key] for key in row.keys()])
        # Respaldo completo para Admin: incluir también tablas que no tienen
        # una hoja visible propia, evitando que una exportación omita datos
        # introducidos por módulos nuevos.
        represented_tables = {
            "students", "partial_grades", "attendance_records",
            "conduct_evaluations", "student_classes", "teacher_settings",
            "teachers", "groups", "subjects", "classes", "grade_audit",
            "settings",
        }
        all_tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        for table_row in all_tables:
            table_name = table_row["name"]
            if table_name in represented_tables:
                continue
            sheet = workbook.create_sheet(f"BD_{table_name}"[:31])
            rows = connection.execute(f'SELECT * FROM "{table_name}"').fetchall()
            if rows:
                sheet.append(list(rows[0].keys()))
                for row in rows:
                    sheet.append([row[key] for key in row.keys()])
    for sheet in workbook.worksheets:
        sheet.freeze_panes = "A2"
        for column in sheet.columns:
            sheet.column_dimensions[column[0].column_letter].width = min(max(max(len(str(cell.value or "")) for cell in column) + 2, 12), 38)
    output = io.BytesIO(); workbook.save(output); output.seek(0)
    return send_file(output, as_attachment=True, download_name="respaldo-notas.xlsx", mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.get("/admin/database")
@admin_required
def database_admin():
    with db() as connection:
        tables = ("teachers", "groups", "subjects", "classes", "students", "partial_grades", "grade_audit")
        counts = [(table, connection.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]) for table in tables]
    backup_dir = os.path.join(BASE_DIR, "data", "backups")
    backups = []
    if os.path.isdir(backup_dir):
        backups = sorted((name for name in os.listdir(backup_dir) if name.endswith(".db")), reverse=True)
    return render_template("database.html", counts=counts, backups=backups)


@app.post("/admin/reset-default-password")
@admin_required
def reset_default_admin_password():
    with db() as connection:
        connection.execute("UPDATE teachers SET password=? WHERE is_admin=1", (generate_password_hash("admin123"),))
    flash("La clave del administrador fue restaurada a: admin123", "success")
    return redirect(url_for("index"))


@app.post("/admin/database/backup")
@admin_required
def create_database_backup_route():
    path = create_database_backup("manual")
    flash(f"Respaldo creado: {os.path.basename(path)}", "success")
    return redirect(url_for("database_admin"))


@app.post("/admin/database/reset")
@admin_required
def reset_database_route():
    if request.form.get("confirmation") != "LIMPIAR":
        flash("Escribe LIMPIAR para confirmar la eliminación de los datos académicos.", "error")
        return redirect(url_for("database_admin"))
    path = create_database_backup("antes-de-limpiar")
    reset_academic_data()
    session.pop("setup_complete", None)
    flash(f"Base limpiada. Se creó el respaldo automático {os.path.basename(path)}.", "success")
    return redirect(url_for("index"))


@app.get("/backup.db")
@admin_required
def backup_database():
    if not os.path.isfile(DB_PATH):
        return "Base de datos no encontrada", 404
    return send_file(DB_PATH, as_attachment=True, download_name="respaldo-notas.db", mimetype="application/octet-stream")


@app.post("/import.xlsx")
@teacher_required
def import_xlsx():
    uploaded = request.files.get("workbook")
    if not uploaded or not uploaded.filename.lower().endswith((".xlsx", ".xlsm")):
        flash("Selecciona un archivo Excel .xlsx válido.", "error")
        return redirect(url_for("config"))
    try:
        workbook = load_workbook(uploaded, data_only=True)
        students_sheet = workbook["Estudiantes"]
        grades_sheet = workbook["Notas"]
        with db() as connection:
            teacher_id = session.get("teacher_id")
            if not (teacher_is_admin(teacher_id) or is_guide_teacher(teacher_id)):
                flash("Solo el administrador o el docente guía pueden importar datos.", "error")
                return redirect(url_for("config"))
            student_ids = {}
            for row in students_sheet.iter_rows(min_row=2, values_only=True):
                code, name, subject, group_name, section, conduct, observations = (str(value or "").strip() for value in (list(row) + [""] * 7)[:7])
                if not code or not name:
                    continue
                group_name = group_name or "Grupo"
                connection.execute("INSERT OR IGNORE INTO groups(name,teacher_id) VALUES(?,?)", (group_name, teacher_id))
                group_id = connection.execute("SELECT id FROM groups WHERE name=? AND teacher_id=?", (group_name, teacher_id)).fetchone()["id"]
                connection.execute("""INSERT INTO students(code,name,subject,section,conduct,observations,teacher_id) VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(code) DO UPDATE SET name=excluded.name,subject=excluded.subject,section=excluded.section,
                    conduct=excluded.conduct,observations=excluded.observations""",
                    (code, name, subject, section, conduct, observations, teacher_id))
                connection.execute("UPDATE students SET group_id=? WHERE code=? AND teacher_id=?", (group_id, code, teacher_id))
            for row in connection.execute("SELECT id,code FROM students WHERE teacher_id=?", (teacher_id,)):
                student_ids[row["code"]] = row["id"]
            for row in grades_sheet.iter_rows(min_row=2, values_only=True):
                if not row or not row[0] or not row[1] or row[0] not in student_ids:
                    continue
                values = list(row) + [""] * 22
                code, partial = str(values[0]).strip(), int(values[1])
                works = [values[index] or 0 for index in (2, 4, 6, 8, 10, 12)]
                dates = [str(values[index] or "").strip() for index in (3, 5, 7, 9, 11, 13)]
                exam = values[15] or 0
                exam_date = str(values[16] or "").strip()
                recovery_type = str(values[17] or "").strip()
                recovery_score = values[18] or 0
                recovery_date = str(values[19] or "").strip()
                status = str(values[20] or "En proceso").strip()
                attendance = values[21] or 0
                comments = str(values[22] or "").strip()
                if partial not in range(1, 5) or any(float(value) < 0 or float(value) > 10 for value in works) or float(exam) < 0 or float(exam) > 40 or float(recovery_score) < 0 or float(recovery_score) > 40 or float(attendance) < 0 or float(attendance) > 100 or (recovery_type and sum(float(value) for value in works) <= 50):
                    continue
                connection.execute("""INSERT INTO partial_grades(student_id,partial,subject_id,work1,work2,work3,work4,work5,work6,exam,exam_date,recovery_type,recovery_score,recovery_date,status,attendance,comments,work1_date,work2_date,work3_date,work4_date,work5_date,work6_date)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(student_id,partial,subject_id) DO UPDATE SET work1=excluded.work1,work2=excluded.work2,work3=excluded.work3,work4=excluded.work4,work5=excluded.work5,work6=excluded.work6,exam=excluded.exam,exam_date=excluded.exam_date,recovery_type=excluded.recovery_type,recovery_score=excluded.recovery_score,recovery_date=excluded.recovery_date,status=excluded.status,attendance=excluded.attendance,comments=excluded.comments,work1_date=excluded.work1_date,work2_date=excluded.work2_date,work3_date=excluded.work3_date,work4_date=excluded.work4_date,work5_date=excluded.work5_date,work6_date=excluded.work6_date""",
                    (student_ids[code], partial, None, *works, exam, exam_date, recovery_type, recovery_score, recovery_date, status, attendance, comments, *dates))
            if "Configuración" in workbook.sheetnames:
                imported_config = {str(row[0]).strip(): row[1] for row in workbook["Configuración"].iter_rows(min_row=2, values_only=True) if row[0]}
                connection.execute("UPDATE teacher_settings SET school_name=?,teacher_name=?,group_name=?,evaluation_criteria=? WHERE teacher_id=?",
                                   (str(imported_config.get("school_name", "Colegio") or "Colegio"),
                                    str(imported_config.get("teacher_name", "Docente") or "Docente"),
                                    str(imported_config.get("group_name", "Grupo") or "Grupo"),
                                    str(imported_config.get("evaluation_criteria", "") or ""), teacher_id))
        flash("Datos importados correctamente. Los registros existentes fueron actualizados por código.", "success")
    except Exception as error:
        flash(f"No se pudo importar el archivo: {error}", "error")
    return redirect(url_for("config"))


@app.get("/statistics")
@teacher_required
def statistics():
    teacher_id = session.get("teacher_id")
    with db() as connection:
        if teacher_is_admin(teacher_id) or teacher_is_secretary(teacher_id):
            students = connection.execute("""
                SELECT s.*, g.name AS group_name
                FROM students s LEFT JOIN groups g ON g.id=s.group_id
                WHERE s.enrollment_status='active'
                ORDER BY s.name
            """).fetchall()
            withdrawn_students = connection.execute("""
                SELECT s.*, g.name AS group_name
                FROM students s LEFT JOIN groups g ON g.id=s.group_id
                WHERE s.enrollment_status='withdrawn'
                ORDER BY s.name
            """).fetchall()
        else:
            students = connection.execute("""
                SELECT s.*, g.name AS group_name FROM students s
                LEFT JOIN groups g ON g.id=s.group_id
                WHERE s.enrollment_status='active' AND (g.teacher_id=? OR (s.group_id IS NULL AND s.teacher_id=?))
                ORDER BY s.name
            """, (teacher_id, teacher_id)).fetchall()
            withdrawn_students = connection.execute("""
                SELECT s.*, g.name AS group_name FROM students s
                LEFT JOIN groups g ON g.id=s.group_id
                WHERE s.enrollment_status='withdrawn' AND (g.teacher_id=? OR (s.group_id IS NULL AND s.teacher_id=?))
                ORDER BY s.name
            """, (teacher_id, teacher_id)).fetchall()
        subject_rows = connection.execute("SELECT id,name FROM subjects").fetchall()
    subject_names = {row["id"]: row["name"] for row in subject_rows}
    summaries = []
    failed_subjects = []
    for student in students:
        subjects, final = summary(student)
        for sid, data in subjects.items():
            subject_name = subject_names.get(sid, "General") if sid else "General"
            annual_average = round(data["total"] / 4, 2)
            item = {"student": student, "subject_id": sid, "subject_name": subject_name,
                    "partials": data["partials"], "total": data["total"],
                    "annual_average": annual_average, "overall": final}
            summaries.append(item)
            # Conducta is not an academic subject and must not appear as a failed class.
            if sid and subject_name.strip().casefold() != "conducta" and annual_average < 60:
                failed_subjects.append(item)
    partial_stats = []
    for partial in PARTIALS:
        values = [item["partials"][partial]["result"] for item in summaries if partial in item["partials"]]
        partial_stats.append({"name": partial_name(partial), "average": round(sum(values) / len(values), 2) if values else 0,
                              "approved": sum(value >= 60 for value in values), "count": len(values)})
    failed_students = len({item["student"]["id"] for item in failed_subjects})
    # MINED: la promoción se determina por materias académicas; Conducta y
    # demás componentes formativos se reportan aparte y no cuentan como
    # asignaturas aplazadas. Con 1–2 materias hay derecho a extraordinario;
    # con más de 2 corresponde no promoción (Normativa, arts. 41–45).
    formative_tokens = ("conducta", "creciendo en valores", "educacion fisica", "talleres de arte", "dignidad")
    student_results = []
    for student in students:
        rows = [item for item in summaries if item["student"]["id"] == student["id"]]
        academic_failed = [item for item in rows if not any(token in item["subject_name"].casefold().replace("á", "a").replace("é", "e").replace("í", "i").replace("ó", "o").replace("ú", "u") for token in formative_tokens) and item["annual_average"] < 60]
        failed_count = len(academic_failed)
        academic_rows = [item for item in rows if not any(token in item["subject_name"].casefold().replace("á", "a").replace("é", "e").replace("í", "i").replace("ó", "o").replace("ú", "u") for token in formative_tokens)]
        general_average = sum(item["annual_average"] for item in academic_rows) / len(academic_rows) if academic_rows else 0
        if failed_count == 0:
            status = "Excelencia" if general_average > 95 else "Aprobado"
        elif failed_count <= 2:
            status = "Con derecho a extraordinaria"
        else:
            status = "Sin derecho a extraordinaria / no promovido"
        student_results.append({"student": student, "status": status, "failed_count": failed_count, "failed_subjects": academic_failed})
    result_counts = {label: sum(result["status"] == label for result in student_results) for label in ("Aprobado", "Con derecho a extraordinaria", "Sin derecho a extraordinaria / no promovido", "Excelencia")}
    return render_template("statistics.html", summaries=summaries, partial_stats=partial_stats,
                           failed_subjects=failed_subjects, failed_students=failed_students,
                           withdrawn_students=withdrawn_students, student_results=student_results,
                           result_counts=result_counts)





@app.get("/print-reports")
@report_access_required
def print_reports():
    teacher_id = session.get("teacher_id")
    search = request.args.get("q", "").strip()
    filter_group = request.args.get("group_id", type=int)
    with db() as connection:
        if teacher_is_admin(teacher_id) or teacher_is_secretary(teacher_id):
            query = """
                SELECT s.*, g.name AS group_name FROM students s
                LEFT JOIN groups g ON g.id=s.group_id
                WHERE 1=1
            """
            params = []
        elif get_teacher_role(teacher_id) == "guide":
            query = """
                SELECT s.*, g.name AS group_name FROM students s
                LEFT JOIN groups g ON g.id=s.group_id
                WHERE g.teacher_id=? OR (s.group_id IS NULL AND s.teacher_id=?)
            """
            params = [teacher_id, teacher_id]
        else:
            query = """
                SELECT DISTINCT s.*, g.name AS group_name
                FROM students s
                LEFT JOIN groups g ON g.id=s.group_id
                LEFT JOIN student_classes sc ON sc.student_id=s.id
                LEFT JOIN classes c ON c.id=sc.class_id
                WHERE s.teacher_id=? OR c.teacher_id=?
            """
            params = [teacher_id, teacher_id]
        query += " AND (s.name LIKE ? OR s.code LIKE ?)" if search else ""
        if search:
            params.extend([f"%{search}%", f"%{search}%"])
        if filter_group:
            query += " AND s.group_id=?"
            params.append(filter_group)
        query += " ORDER BY g.name, s.name"
        students = connection.execute(query, params).fetchall()
        groups = connection.execute("SELECT id,name FROM groups ORDER BY name").fetchall()
        class_options = []
        if students:
            student_placeholders = ",".join("?" for _ in students)
            class_options = connection.execute(
                f"""
                SELECT DISTINCT c.id, c.name AS class_name, s.name AS subject_name,
                       g.name AS group_name, c.grade, c.section
                FROM student_classes sc
                JOIN classes c ON c.id=sc.class_id
                JOIN subjects s ON s.id=c.subject_id
                LEFT JOIN groups g ON g.id=c.group_id
                WHERE sc.student_id IN ({student_placeholders})
                ORDER BY s.name, g.name, c.grade, c.section, c.name
                """,
                tuple(student["id"] for student in students),
            ).fetchall()
    return render_template(
        "print_reports.html",
        students=students,
        groups=groups,
        class_options=class_options,
        search=search,
        filter_group=filter_group,
    )


def requested_partials(source, default_all=True):
    selected = []
    for value in source.getlist("partial"):
        try:
            number = int(value)
            if number in PARTIALS and number not in selected:
                selected.append(number)
        except (TypeError, ValueError):
            continue
    return sorted(selected) or (list(PARTIALS) if default_all else [])


CONDUCT_DETAIL_FIELDS = {
    "quantitative": ("Cuantitativa", 0.85),
    "qualitative": ("Cualitativa", 0.9),
    "criteria": ("Criterios utilizados", 2.1),
    "incidents": ("Incidentes registrados", 2.0),
    "observations": ("Observaciones", 2.1),
}


def requested_conduct_options(source):
    if source.get("conduct_filter") != "1":
        return {"include": True, "fields": set(CONDUCT_DETAIL_FIELDS)}
    return {
        "include": source.get("include_conduct") == "1",
        "fields": set(source.getlist("conduct_field")) & set(CONDUCT_DETAIL_FIELDS),
    }


def make_certificate_pdf(student_id, subject_ids, selected_partials, include_average=True, formal_tables=True):
    """Genera una constancia interna con materias y cortes elegidos."""
    teacher_id = session.get("teacher_id")
    if not teacher_can_access_student(student_id, teacher_id):
        return "Estudiante no encontrado", 404
    allowed = {row["id"] for row in get_teacher_subjects_for_student(student_id, teacher_id)}
    subject_ids = [sid for sid in subject_ids if sid in allowed]
    if not subject_ids or not selected_partials:
        flash("Selecciona al menos una materia y un parcial.", "error")
        return redirect(url_for("certificates"))
    with db() as connection:
        student = connection.execute(
            "SELECT s.*, g.name AS group_name, g.grade AS group_grade, g.section AS group_section, "
            "g.academic_year AS group_year FROM students s LEFT JOIN groups g ON g.id=s.group_id WHERE s.id=?",
            (student_id,),
        ).fetchone()
        subjects = connection.execute(
            "SELECT id,name FROM subjects WHERE id IN ({}) ORDER BY name".format(",".join("?" for _ in subject_ids)),
            tuple(subject_ids),
        ).fetchall()
        grades = connection.execute(
            "SELECT * FROM partial_grades WHERE student_id=? AND subject_id IN ({}) AND partial IN ({}) ORDER BY subject_id,partial".format(
                ",".join("?" for _ in subject_ids), ",".join("?" for _ in selected_partials)
            ),
            (student_id, *subject_ids, *selected_partials),
        ).fetchall()
        conduct_subject_ids = [row["id"] for row in subjects if row["name"].strip().lower() == "conducta"]
        conduct_rows = connection.execute("SELECT partial,quantitative FROM conduct_evaluations WHERE student_id=? AND partial IN ({})".format(",".join("?" * len(selected_partials))), (student_id, *selected_partials)).fetchall() if conduct_subject_ids else []
        current = settings()
        guide = current.get("teacher_name") or "____________________________"
    if not student:
        return "Estudiante no encontrado", 404
    grade_map = {(row["subject_id"], row["partial"]): applied_grade({**dict(row), "result": grade_value(row)}) for row in grades}
    for subject_id in conduct_subject_ids:
        for row in conduct_rows:
            grade_map[(subject_id, row["partial"])] = row["quantitative"]
    styles = getSampleStyleSheet()
    title = ParagraphStyle("certificate_title", parent=styles["Title"], alignment=TA_CENTER, fontName=PDF_FONT_BOLD, fontSize=16, leading=20, spaceAfter=6)
    center = ParagraphStyle("certificate_center", parent=styles["Normal"], alignment=TA_CENTER, fontSize=10, leading=13)
    small = ParagraphStyle("certificate_small", parent=styles["Normal"], fontSize=8.5, leading=10)
    header = ParagraphStyle("certificate_header", parent=styles["Normal"], alignment=TA_CENTER, fontName=PDF_FONT_BOLD, fontSize=9, leading=11)
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=legal, rightMargin=42, leftMargin=42, topMargin=36, bottomMargin=36,
                            title=f"Constancia de calificaciones - {student['name']}")
    story = [Paragraph(escape(current.get("school_name") or "Centro educativo"), title),
             Paragraph("CONSTANCIA INTERNA DE CALIFICACIONES", title),
             Paragraph("Documento emitido por el centro educativo para fines de consulta y trámite escolar.", center), Spacer(1, 14)]
    identity = [[Paragraph("ESTUDIANTE", header), Paragraph("CÓDIGO", header), Paragraph("GRADO / GRUPO", header), Paragraph("AÑO LECTIVO", header)],
                [Paragraph(escape(student["name"]), center), Paragraph(escape(student["code"]), center), Paragraph(escape(f"{student['group_grade'] or ''} {student['group_name'] or ''}".strip() or "—"), center), Paragraph(escape(str(student["group_year"] or current.get("academic_year") or "—")), center)]]
    identity_table = Table(identity, colWidths=[2.7*inch, 1.15*inch, 1.45*inch, 1.0*inch], hAlign="CENTER")
    identity_style = [("VALIGN", (0,0), (-1,-1), "MIDDLE"), ("LEFTPADDING", (0,0), (-1,-1), 6), ("RIGHTPADDING", (0,0), (-1,-1), 6)]
    identity_table.setStyle(TableStyle(identity_style))
    story.append(identity_table)
    story.append(Spacer(1, 18))
    columns = ["Materia"] + [partial_name(p).replace("Parcial ", "P. ") for p in selected_partials]
    if include_average:
        columns.append("Promedio")
    data = [[Paragraph(escape(col), header) for col in columns]]
    for subject in subjects:
        values = [Paragraph(escape(subject["name"]), small)]
        scores = [grade_map.get((subject["id"], p)) for p in selected_partials]
        values.extend(Paragraph(str(round(score)) if score is not None else "SC", center) for score in scores)
        if include_average:
            valid = [score for score in scores if score is not None]
            values.append(Paragraph(str(round(sum(valid) / len(valid))) if valid else "SC", center))
        data.append(values)
    widths = [3.1*inch] + [0.72*inch] * len(selected_partials) + ([0.85*inch] if include_average else [])
    table = Table(data, colWidths=widths, repeatRows=1, hAlign="CENTER")
    table_style = [("TEXTCOLOR", (0,0), (-1,0), colors.black), ("VALIGN", (0,0), (-1,-1), "MIDDLE"), ("ALIGN", (1,1), (-1,-1), "CENTER"), ("LEFTPADDING", (0,0), (-1,-1), 5), ("RIGHTPADDING", (0,0), (-1,-1), 5), ("TOPPADDING", (0,0), (-1,-1), 7), ("BOTTOMPADDING", (0,0), (-1,-1), 7)]
    # Las casillas se reservan exclusivamente para la tabla de notas.
    if formal_tables: table_style.append(("GRID", (0,0), (-1,-1), 0.6, colors.black))
    subject_colors = ["#ffffff", "#eaf4ff"]
    for row_index, _subject in enumerate(subjects, start=1):
        table_style.append(("BACKGROUND", (0, row_index), (-1, row_index), colors.HexColor(subject_colors[(row_index - 1) % len(subject_colors)])))
        table_style.append(("FONTNAME", (0, row_index), (0, row_index), PDF_FONT_BOLD))
    table.setStyle(TableStyle(table_style))
    story.extend([table, Spacer(1, 14), Paragraph("Escalas", header)])
    scale = [[Paragraph("Cuantitativa", header), Paragraph("Cualitativa", header), Paragraph("Equivalencia", header)],
             [Paragraph("90–100", center), Paragraph("Aprendizaje Avanzado (AA)", center), Paragraph("AA", center)],
             [Paragraph("76–89", center), Paragraph("Aprendizaje Satisfactorio (AS)", center), Paragraph("AS", center)],
             [Paragraph("60–75", center), Paragraph("Aprendizaje Fundamental (AF)", center), Paragraph("AF", center)],
             [Paragraph("Menos de 60", center), Paragraph("Aprendizaje Inicial (AI)", center), Paragraph("AI", center)]]
    scale_table = Table(scale, colWidths=[1.35*inch, 3.25*inch, 1.1*inch], hAlign="CENTER")
    scale_style = [("VALIGN", (0,0), (-1,-1), "MIDDLE")]
    scale_table.setStyle(TableStyle(scale_style))
    story.append(scale_table)
    story.extend([Spacer(1, 18), Paragraph(f"Parciales incluidos: {escape(', '.join(partial_name(p) for p in selected_partials))}. Se muestra SC cuando no existe calificación registrada.", small), Spacer(1, 32)])
    signatures = Table([[Paragraph("____________________________", center), Paragraph("____________________________", center)], [Paragraph("Docente guía", center), Paragraph("Director(a) / responsable", center)], [Paragraph(escape(guide), center), Paragraph("____________________________", center)]], colWidths=[3.1*inch, 3.1*inch], hAlign="CENTER")
    signature_style = [("VALIGN", (0,0), (-1,-1), "MIDDLE"), ("TOPPADDING", (0,0), (-1,-1), 3), ("BOTTOMPADDING", (0,0), (-1,-1), 3)]
    signatures.setStyle(TableStyle(signature_style))
    story.append(signatures)
    def certificate_page(canvas, page_doc):
        draw_standard_pdf_header(canvas, page_doc, current.get("school_name") or "Centro educativo", student["group_year"] or current.get("academic_year") or datetime.now().year)
    doc.build(story, onFirstPage=certificate_page, onLaterPages=certificate_page)
    buffer.seek(0)
    filename = secure_filename(f"constancia-{student['name']}-{student['group_grade'] or 'grado'}.pdf")
    return send_file(buffer, mimetype="application/pdf", as_attachment=True, download_name=filename)


@app.get("/reports/<int:student_id>/pdf")
@report_access_required
def teacher_pdf(student_id):
    if not teacher_can_access_student(student_id):
        return "Estudiante no encontrado", 404
    if request.args.getlist("partial") or request.args.get("class_filter") == "1":
        selected_class_ids = []
        for value in request.args.getlist("class_id"):
            try:
                selected_class_ids.append(int(value))
            except (TypeError, ValueError):
                continue
        return make_pdf(
            [student_id],
            requested_partials(request.args),
            selected_class_ids=selected_class_ids if request.args.get("class_filter") == "1" else None,
            final_format=request.args.get("format") == "final",
        )
    with db() as connection:
        student = connection.execute(
            "SELECT s.*, g.name AS group_name FROM students s "
            "LEFT JOIN groups g ON g.id=s.group_id WHERE s.id=?",
            (student_id,),
        ).fetchone()
        class_options = connection.execute(
            """
            SELECT DISTINCT c.id, c.name AS class_name, s.name AS subject_name,
                   g.name AS group_name, c.grade, c.section
            FROM student_classes sc
            JOIN classes c ON c.id=sc.class_id
            JOIN subjects s ON s.id=c.subject_id
            LEFT JOIN groups g ON g.id=c.group_id
            WHERE sc.student_id=?
            ORDER BY s.name, g.name, c.grade, c.section, c.name
            """,
            (student_id,),
        ).fetchall()
    return render_template(
        "report_options.html",
        student=student,
        class_options=class_options,
    )


@app.get("/students/<int:student_id>/conduct-report.pdf")
@report_access_required
def conduct_report_pdf(student_id):
    if not teacher_can_access_student(student_id):
        return "Estudiante no encontrado", 404
    selected_partials = [int(value) for value in request.args.getlist("partial") if value.isdigit() and 1 <= int(value) <= 4] or [1, 2, 3, 4]
    report_detail = request.args.get("detail", "detailed")
    with db() as connection:
        student = connection.execute("""SELECT s.name,s.code,s.group_id,g.name AS group_name,g.grade,g.section
            FROM students s LEFT JOIN groups g ON g.id=s.group_id WHERE s.id=?""", (student_id,)).fetchone()
        placeholders = ",".join("?" * len(selected_partials))
        conduct_rows = connection.execute(f"SELECT * FROM conduct_evaluations WHERE student_id=? AND partial IN ({placeholders}) ORDER BY partial", (student_id, *selected_partials)).fetchall()
        attendance = connection.execute("""SELECT partial,status,COUNT(DISTINCT attendance_date) AS total FROM attendance_records
            WHERE student_id=? AND group_id=? GROUP BY partial,status""", (student_id, student["group_id"] if student else None)).fetchall()
    if not student:
        return "Estudiante no encontrado", 404
    school = settings()
    attendance_map = {}
    for row in attendance:
        attendance_map.setdefault(row["partial"], {})[row["status"]] = row["total"]
    output = io.BytesIO()
    document = SimpleDocTemplate(output, pagesize=A4, rightMargin=36, leftMargin=36, topMargin=32, bottomMargin=32)
    styles = getSampleStyleSheet()
    title = ParagraphStyle("conduct_title", parent=styles["Title"], alignment=TA_CENTER, fontName=PDF_FONT_BOLD, fontSize=16)
    small = ParagraphStyle("conduct_small", parent=styles["Normal"], fontSize=8, leading=10)
    story = [Paragraph(escape(school.get("school_name", "Centro educativo")), title),
             Paragraph("REPORTE INSTITUCIONAL DE SEGUIMIENTO Y EVALUACIÓN FORMATIVA", title), Spacer(1, 8),
             Paragraph("Instrumento interno del centro educativo · No sustituye los formatos oficiales del MINED", small), Spacer(1, 8),
             Paragraph(f"Estudiante: {escape(student['name'])} · Código: {escape(student['code'])}", styles["Normal"]),
             Paragraph(f"Grupo: {escape(student['group_name'] or '')} · Grado: {escape(student['grade'] or '')} {escape(student['section'] or '')}", styles["Normal"]),
             Paragraph(f"Docente guía: {escape(school.get('teacher_name', ''))} · Año lectivo: {datetime.now().year}", styles["Normal"]), Spacer(1, 12)]
    headers = ["Parcial", "Fecha", "Asistencia", "Responsabilidad", "Disciplina", "Respeto", "Puntualidad", "Participación", "Orden", "Solidaridad", "Equipo", "Tareas", "Nota"]
    data = [headers]
    for row in conduct_rows:
        try: dimensions = json.loads(row["dimensions"] or "{}")
        except (TypeError, ValueError): dimensions = {}
        counts = attendance_map.get(row["partial"], {})
        attendance_pct = min(100, round(min(40, counts.get("P", 0)) * 100 / 40))
        final_score = min(100, round(attendance_pct * 0.1 + sum(min(10, max(0, float(dimensions.get(key, 0) or 0))) for key in ("responsibility","discipline","respect","punctuality","participation","order","solidarity","teamwork","tasks"))))
        data.append([partial_name(row["partial"]), row["evaluation_date"] or "Sin fecha", f"{attendance_pct}%", *(str(dimensions.get(key, 0)) for key in ("responsibility","discipline","respect","punctuality","participation","order","solidarity","teamwork","tasks")), str(final_score)])
    table = Table(data, repeatRows=1, colWidths=[45, 50, 45] + [42] * 10)
    table.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,0), "#17365d"), ("TEXTCOLOR", (0,0), (-1,0), colors.white), ("FONTNAME", (0,0), (-1,0), PDF_FONT_BOLD), ("FONTSIZE", (0,0), (-1,-1), 6), ("GRID", (0,0), (-1,-1), .4, colors.grey), ("ALIGN", (2,0), (-1,-1), "CENTER"), ("VALIGN", (0,0), (-1,-1), "MIDDLE")]))
    story += [table, Spacer(1, 12), Paragraph("Criterios e indicadores observados", styles["Heading3"]),
              Paragraph("Asistencia, responsabilidad, disciplina, respeto, puntualidad, participación, orden y aseo, solidaridad, trabajo en equipo y cumplimiento de tareas. La valoración debe sustentarse en evidencias observables y retroalimentación formativa.", small), Spacer(1, 8),
              Paragraph("Observaciones e incidencias por parcial", styles["Heading3"])]
    for row in conduct_rows if report_detail == "detailed" else []:
        story.append(Paragraph(f"{partial_name(row['partial'])}: {escape(row['observations'] or 'Sin observaciones')} · Incidentes: {escape(row['incidents'] or 'Ninguno')}", small))
    story += [Spacer(1, 18), Paragraph("EVIDENCIAS Y ACUERDOS DE MEJORA", styles["Heading3"]),
              Paragraph("Registrar aquí compromisos, acompañamiento familiar y acciones de mejora acordadas.", small), Spacer(1, 24),
              Table([["____________________________", "____________________________", "____________________________"],
                     ["Docente guía", "Padre/madre/tutor", "Estudiante"]], colWidths=[170, 170, 170], style=TableStyle([("ALIGN", (0,0), (-1,-1), "CENTER"), ("FONTSIZE", (0,0), (-1,-1), 8)])),
              Spacer(1, 10), Paragraph("La evaluación se utiliza para acompañar el desarrollo integral del estudiante, orientar la mejora y documentar evidencias del proceso.", small)]
    def conduct_page(canvas, page_doc):
        draw_standard_pdf_header(canvas, page_doc, school.get("school_name") or "Centro educativo", school.get("academic_year") or datetime.now().year)
    document.build(story, onFirstPage=conduct_page, onLaterPages=conduct_page)
    output.seek(0)
    return send_file(output, mimetype="application/pdf", as_attachment=True, download_name=f"conducta-{secure_filename(student['name'])}.pdf")


@app.get("/students/<int:student_id>/conduct-report")
@report_access_required
def conduct_report_options(student_id):
    if not teacher_can_access_student(student_id):
        return "Estudiante no encontrado", 404
    with db() as connection:
        student = connection.execute("SELECT id,name,code FROM students WHERE id=?", (student_id,)).fetchone()
    return render_template("conduct_report_options.html", student=student)


@app.post("/reports/<int:student_id>/pdf")
@report_access_required
def teacher_student_pdf(student_id):
    if not teacher_can_access_student(student_id):
        return "Estudiante no encontrado", 404
    selected_partials = requested_partials(
        request.form,
        default_all=request.form.get("partial_filter") != "1",
    )
    has_class_filter = request.form.get("class_filter") == "1"
    selected_class_ids = []
    for value in request.form.getlist("class_id"):
        try:
            selected_class_ids.append(int(value))
        except (TypeError, ValueError):
            flash("La selección de clases no es válida.", "error")
            return redirect(url_for("teacher_pdf", student_id=student_id))
    return make_pdf(
        [student_id],
        selected_partials,
        selected_class_ids=selected_class_ids if has_class_filter else None,
        conduct_options=requested_conduct_options(request.form),
        final_format=request.form.get("format") == "final",
    )


@app.post("/reports/pdf")
@report_access_required
def teacher_selected_pdf():
    student_ids = []
    for value in request.form.getlist("student_id"):
        try:
            student_ids.append(int(value))
        except ValueError:
            continue
    if not student_ids:
        flash("Selecciona al menos un estudiante.", "error")
        return redirect(url_for("print_reports"))
    selected_partials = requested_partials(
        request.form,
        default_all=request.form.get("partial_filter") != "1",
    )
    has_class_filter = request.form.get("class_filter") == "1"
    selected_class_ids = []
    for value in request.form.getlist("class_id"):
        try:
            class_id = int(value)
            if class_id not in selected_class_ids:
                selected_class_ids.append(class_id)
        except (TypeError, ValueError):
            continue
    return make_pdf(
        student_ids,
        selected_partials,
        selected_class_ids=selected_class_ids if has_class_filter else None,
        conduct_options=requested_conduct_options(request.form),
        final_format=request.form.get("format") == "final",
    )


def grade_sheet_data(teacher_id, group_id=None, class_ids=None):
    """Return the teacher's classes, students and four-partial grade matrix."""
    with db() as connection:
        can_view_all = (teacher_is_admin(teacher_id) or teacher_is_director(teacher_id)
                        or teacher_is_secretary(teacher_id))
        class_params = [] if can_view_all else [teacher_id, teacher_id]
        class_scope = "" if can_view_all else "WHERE (c.teacher_id=? OR c.group_id IN (SELECT id FROM groups WHERE teacher_id=?))"
        class_sql = """SELECT c.id,c.name,c.subject_id,c.display_order,s.name AS subject_name
            FROM classes c JOIN subjects s ON s.id=c.subject_id
            {class_scope}""".format(class_scope=class_scope)
        if group_id:
            class_sql += " AND c.group_id=?"; class_params.append(group_id)
        if class_ids:
            class_sql += " AND c.id IN ({})".format(",".join("?" for _ in class_ids)); class_params.extend(class_ids)
        # Keep the same subject/group ordering used by the boletín so both
        # documents present the classes in an identical sequence.
        class_sql += " ORDER BY c.group_id, COALESCE(c.display_order, 9999), c.grade, c.section, c.name"
        classes = connection.execute(class_sql, class_params).fetchall()
        classes = sorted(classes, key=lambda row: (row["display_order"] if row["display_order"] is not None else 9999, mined_subject_order(row["subject_name"])))
        if not classes: return [], []
        ids = [row["id"] for row in classes]
        marks = connection.execute("""SELECT s.id AS student_id,c.id AS class_id,pg.*
            FROM students s JOIN classes c ON c.id IN ({})
            LEFT JOIN partial_grades pg ON pg.student_id=s.id AND pg.subject_id=c.subject_id
            WHERE s.enrollment_status='active'
              AND (s.group_id=c.group_id OR EXISTS (
                  SELECT 1 FROM student_classes sc WHERE sc.student_id=s.id AND sc.class_id=c.id
              ))
            ORDER BY pg.partial""".format(",".join("?" for _ in ids)), ids).fetchall()
        students = connection.execute("""SELECT DISTINCT s.id,s.name,s.code,s.group_id,g.name AS group_name
            FROM students s LEFT JOIN groups g ON g.id=s.group_id JOIN classes c ON c.id IN ({})
            WHERE s.enrollment_status='active'
              AND (s.group_id=c.group_id OR EXISTS (
                  SELECT 1 FROM student_classes sc WHERE sc.student_id=s.id AND sc.class_id=c.id
              ))
            ORDER BY s.name COLLATE NOCASE""".format(",".join("?" for _ in ids)), ids).fetchall()
        conduct_marks = connection.execute("""SELECT ce.student_id,c.id AS class_id,ce.partial,ce.quantitative
            FROM conduct_evaluations ce JOIN classes c ON c.id IN ({})
            JOIN subjects s ON s.id=c.subject_id AND lower(trim(s.name))='conducta'
            WHERE ce.student_id IN (SELECT id FROM students WHERE enrollment_status='active')
            ORDER BY ce.partial""".format(",".join("?" for _ in ids)), ids).fetchall()
    by_student = {row["id"]: {"student": row, "grades": {cid: {} for cid in ids}} for row in students}
    for row in marks:
        if row["student_id"] in by_student and row["partial"]:
            item = {**dict(row), "result": applied_grade(dict(row))}
            by_student[row["student_id"]]["grades"][row["class_id"]][row["partial"]] = item["result"]
    for row in conduct_marks:
        if row["student_id"] in by_student and row["partial"] and row["class_id"] in by_student[row["student_id"]]["grades"]:
            by_student[row["student_id"]]["grades"][row["class_id"]][row["partial"]] = row["quantitative"]
    return classes, list(by_student.values())


@app.post("/grade-sheet/order")
@teacher_required
def grade_sheet_order():
    teacher_id = session.get("teacher_id")
    group_id = request.form.get("group_id", type=int)
    ordered_ids = [int(value) for value in request.form.getlist("class_order") if value.isdigit()]
    with db() as connection:
        group = connection.execute("SELECT id,teacher_id FROM groups WHERE id=?", (group_id,)).fetchone()
        allowed = teacher_is_admin(teacher_id) or teacher_is_director(teacher_id) or teacher_is_secretary(teacher_id) or (group and group["teacher_id"] == teacher_id)
        existing = {row["id"] for row in connection.execute("SELECT id FROM classes WHERE group_id=?", (group_id,)).fetchall()} if group else set()
        if not allowed or set(ordered_ids) != existing or len(ordered_ids) != len(existing):
            flash("No se pudo guardar el orden de clases.", "error")
            return redirect(url_for("grade_sheet", group_id=group_id))
        for position, class_id in enumerate(ordered_ids, 1):
            connection.execute("UPDATE classes SET display_order=? WHERE id=? AND group_id=?", (position, class_id, group_id))
    flash("Orden de clases guardado para este grupo.", "success")
    return redirect(url_for("grade_sheet", group_id=group_id))


@app.route("/grade-sheet", methods=["GET"])
@teacher_required
def grade_sheet():
    teacher_id = session.get("teacher_id")
    group_id = request.args.get("group_id", type=int)
    with db() as connection:
        if teacher_is_admin(teacher_id) or teacher_is_director(teacher_id) or teacher_is_secretary(teacher_id):
            groups = connection.execute("SELECT DISTINCT g.id,g.name FROM groups g JOIN classes c ON c.group_id=g.id ORDER BY g.name").fetchall()
        else:
            groups = connection.execute("SELECT DISTINCT g.id,g.name FROM groups g JOIN classes c ON c.group_id=g.id WHERE c.teacher_id=? OR g.teacher_id=? ORDER BY g.name", (teacher_id, teacher_id)).fetchall()
        group_info = connection.execute("SELECT name,grade,section,academic_year FROM groups WHERE id=?", (group_id,)).fetchone() if group_id else None
        teacher_info = connection.execute("SELECT name,academic_year FROM teachers WHERE id=?", (teacher_id,)).fetchone()
        guide_info = connection.execute("SELECT t.name FROM groups g LEFT JOIN teachers t ON t.id=g.teacher_id WHERE g.id=?", (group_id,)).fetchone() if group_id else None
    classes, students = grade_sheet_data(teacher_id, group_id)
    current = settings(teacher_id)
    sheet_info = {"school_name": current.get("school_name") or "Centro educativo", "school_code": current.get("school_code") or "", "teacher_name": teacher_info["name"] if teacher_info else current.get("teacher_name") or "", "academic_year": (group_info["academic_year"] if group_info else None) or (teacher_info["academic_year"] if teacher_info else None) or current.get("academic_year") or "", "group_name": group_info["name"] if group_info else "Todos mis grupos", "grade": group_info["grade"] if group_info else "", "section": group_info["section"] if group_info else ""}
    return render_template("grade_sheet.html", groups=groups, selected_group=group_id, classes=classes, students=students, sheet_info=sheet_info)


@app.post("/grade-sheet/pdf")
@teacher_required
def grade_sheet_pdf():
    teacher_id = session.get("teacher_id")
    group_id = request.form.get("group_id", type=int)
    class_ids = [value for value in request.form.getlist("class_id") if value.isdigit()]
    classes, students = grade_sheet_data(teacher_id, group_id, [int(value) for value in class_ids] or None)
    if not classes or not students:
        flash("No hay clases y estudiantes disponibles para imprimir.", "error")
        return redirect(url_for("grade_sheet", group_id=group_id) if group_id else url_for("grade_sheet"))
    include_code = request.form.get("include_code") == "1"
    current = settings(teacher_id)
    with db() as connection:
        teacher_info = connection.execute("SELECT name,academic_year FROM teachers WHERE id=?", (teacher_id,)).fetchone()
        group_info = connection.execute("SELECT name,grade,section,academic_year FROM groups WHERE id=?", (group_id,)).fetchone() if group_id else None
        guide_info = connection.execute("SELECT t.name FROM groups g LEFT JOIN teachers t ON t.id=g.teacher_id WHERE g.id=?", (group_id,)).fetchone() if group_id else None
    output = io.BytesIO(); page = landscape(legal)
    document = SimpleDocTemplate(output, pagesize=page, rightMargin=18, leftMargin=18, topMargin=18, bottomMargin=68)
    styles = getSampleStyleSheet(); small = ParagraphStyle("sheet_small", parent=styles["Normal"], fontSize=6, leading=7, alignment=TA_CENTER); sheet_title = ParagraphStyle("sheet_title", parent=styles["Heading2"], alignment=TA_CENTER, fontName=PDF_FONT_BOLD, fontSize=14, leading=16); name_style = ParagraphStyle("sheet_name", parent=small, alignment=0)
    # A Legal landscape page fits four class blocks comfortably. More classes
    # continue on additional Legal pages instead of being squeezed or clipped.
    class_chunks = [classes[index:index + 4] for index in range(0, len(classes), 4)]
    story = []
    for chunk_index, class_chunk in enumerate(class_chunks):
        if chunk_index:
            story.append(PageBreak())
        school_name = current.get("school_name") or "Centro educativo"
        teacher_name = (guide_info["name"] if guide_info and guide_info["name"] else None) or (teacher_info["name"] if teacher_info else current.get("teacher_name") or "")
        academic_year = (group_info["academic_year"] if group_info else None) or (teacher_info["academic_year"] if teacher_info else None) or current.get("academic_year") or ""
        group_label = " ".join(str(value) for value in ((group_info["grade"] if group_info else ""), (group_info["name"] if group_info else ""), (group_info["section"] if group_info else "")) if value)
        story.extend([Paragraph(escape(school_name).upper(), sheet_title), Paragraph("SÁBANA DE NOTAS", sheet_title), Paragraph(escape(f"DOCENTE: {teacher_name} · AÑO LECTIVO: {academic_year} · GRUPO: {group_label or 'TODOS MIS GRUPOS'}").upper(), small), Paragraph(escape(f"CÓDIGO DEL COLEGIO: {current.get('school_code') or 'NO REGISTRADO'}").upper(), small), Paragraph(f"CLASES {chunk_index + 1} DE {len(class_chunks)}", small), Spacer(1, 8)])
        fixed_columns = 3 if include_code else 2
        header_top = [Paragraph("No.", small), Paragraph("Estudiante", small)] + ([Paragraph("Código", small)] if include_code else [])
        header_bottom = [Paragraph("", small), Paragraph("", small)] + ([Paragraph("", small)] if include_code else [])
        spans = []
        for offset, item in enumerate(class_chunk):
            start = fixed_columns + offset * 5
            header_top += [Paragraph(escape(item["name"]), small)] * 5
            header_bottom += [Paragraph(label, small) for label in ("IC", "IIC", "IIIC", "IV", "NF")]
            spans.append((start, start + 4))
        rows = [header_top, header_bottom]
        for item in students:
            row = [Paragraph(str(len(rows) - 1), small), Paragraph(escape(item["student"]["name"]), name_style)] + ([Paragraph(escape(item["student"]["code"] or ""), small)] if include_code else [])
            for cls in class_chunk:
                values = item["grades"].get(cls["id"], {})
                scores = [values.get(partial) for partial in range(1, 5)]
                row += [Paragraph(str(round(score)) if score is not None else "—", small) for score in scores]
                valid_scores = [score for score in scores if score is not None]
                average = sum(valid_scores) / len(valid_scores) if valid_scores else None
                row.append(Paragraph(str(round(average)) if average is not None else "—", small))
            rows.append(row)
        widths = [.35*inch, 1.75*inch] + ([.7*inch] if include_code else []) + [.52*inch] * (5 * len(class_chunk))
        table_style = [("GRID", (0,0), (-1,-1), .35, colors.black), ("BACKGROUND", (0,0), (-1,0), "#1769a8"), ("TEXTCOLOR", (0,0), (-1,0), colors.white), ("BACKGROUND", (0,1), (-1,1), "#d9eaf7"), ("FONTNAME", (0,0), (-1,1), PDF_FONT_BOLD), ("VALIGN", (0,0), (-1,-1), "MIDDLE"), ("ALIGN", (1,0), (-1,-1), "CENTER"), ("TOPPADDING", (0,0), (-1,-1), 4), ("BOTTOMPADDING", (0,0), (-1,-1), 4)]
        for start, end in spans:
            table_style.append(("SPAN", (start, 0), (end, 0)))
            table_style.append(("BACKGROUND", (start, 1), (end, 1), "#e8f2f8"))
            table_style.append(("BACKGROUND", (end, 2), (end, -1), "#fff1c2"))
        table = Table(rows, colWidths=widths, repeatRows=2)
        table.setStyle(TableStyle(table_style))
        story.append(table)
    def sheet_footer(canvas, doc):
        canvas.saveState(); y = 24
        sheet_academic_year = (group_info["academic_year"] if group_info else None) or (teacher_info["academic_year"] if teacher_info else None) or current.get("academic_year") or datetime.now().year
        draw_standard_pdf_header(canvas, doc, current.get("school_name") or "Centro educativo", sheet_academic_year)
        canvas.setStrokeColor(colors.HexColor("#9aa8b6")); canvas.setLineWidth(.6)
        block_width = 510
        block_start = (page[0] - block_width) / 2
        canvas.setLineWidth(.6); canvas.line(block_start, y, block_start + 170, y); canvas.setFont("Helvetica", 7); canvas.drawCentredString(block_start + 85, y - 10, "Sello de Dirección")
        canvas.line(block_start + 170, y, block_start + 340, y); canvas.drawCentredString(block_start + 255, y - 9, f"Firma docente guía: {teacher_info['name'] if teacher_info else 'Docente guía'}")
        canvas.line(block_start + 340, y, block_start + 510, y); canvas.drawCentredString(block_start + 425, y - 9, "Firma de Dirección")
        canvas.restoreState()
    document.build(story, onFirstPage=sheet_footer, onLaterPages=sheet_footer); output.seek(0)
    return send_file(output, mimetype="application/pdf", as_attachment=True, download_name="sabana-de-notas.pdf")


@app.post("/grade-sheet/promotion-report.pdf")
@report_access_required
def promotion_report_pdf():
    """Create a configurable promotion/excellence report from the grade sheet."""
    teacher_id = session.get("teacher_id")
    group_id = request.form.get("group_id", type=int)
    report_partial = request.form.get("report_partial", "").strip()
    if report_partial not in {"1", "2", "3", "4"}:
        report_partial = ""
    try:
        excellence_threshold = float(request.form.get("excellence_threshold", 95))
        pass_threshold = float(request.form.get("pass_threshold", 60))
        extraordinary_limit = int(request.form.get("extraordinary_limit", 2))
    except (TypeError, ValueError):
        flash("Los criterios del informe deben ser números válidos.", "error")
        return redirect(url_for("grade_sheet", group_id=group_id) if group_id else url_for("grade_sheet"))
    if not (0 <= pass_threshold <= 100 and 0 <= excellence_threshold <= 100 and 0 <= extraordinary_limit <= 20):
        flash("Revisa los límites de los criterios del informe.", "error")
        return redirect(url_for("grade_sheet", group_id=group_id) if group_id else url_for("grade_sheet"))
    classes, students = grade_sheet_data(teacher_id, group_id)
    if not classes or not students:
        flash("No hay clases y estudiantes disponibles para generar el informe.", "error")
        return redirect(url_for("grade_sheet", group_id=group_id) if group_id else url_for("grade_sheet"))
    if report_partial:
        selected_partial = int(report_partial)
        for item in students:
            item["grades"] = {
                class_id: ({selected_partial: scores[selected_partial]} if selected_partial in scores else {})
                for class_id, scores in item["grades"].items()
            }
    excluded = {value.strip().casefold() for value in request.form.getlist("exclude_subject")}
    def is_formative(name):
        normalized = " ".join((name or "").casefold().replace("á", "a").replace("é", "e").replace("í", "i").replace("ó", "o").replace("ú", "u").split())
        return normalized in excluded or any(token in normalized for token in ("conducta", "creciendo en valores", "educacion fisica", "talleres de arte", "dignidad"))
    rows = []
    for item in students:
        academic = []
        formative = []
        for cls in classes:
            scores = item["grades"].get(cls["id"], {})
            values = [float(scores[p]) for p in range(1, 5) if scores.get(p) is not None]
            if not values:
                continue
            record = (cls["subject_name"], round(sum(values) / len(values), 2))
            (formative if is_formative(cls["subject_name"]) else academic).append(record)
        failed = [(name, score) for name, score in academic if score < pass_threshold]
        all_scores = [score for _, score in academic + formative]
        general_average = round(sum(all_scores) / len(all_scores), 2) if all_scores else 0
        if len(failed) == 0:
            status = "Excelencia académica" if general_average > excellence_threshold else "Aprobado"
        elif len(failed) <= extraordinary_limit:
            status = "Con derecho a evaluación extraordinaria"
        else:
            status = "Sin derecho a evaluación extraordinaria / no promovido"
        details = []
        for cls in classes:
            scores = item["grades"].get(cls["id"], {})
            values = [float(scores[p]) for p in range(1, 5) if scores.get(p) is not None]
            if values and not is_formative(cls["subject_name"]):
                details.append((cls["subject_name"], [scores.get(p) for p in range(1, 5)], round(sum(values) / len(values), 2)))
        rows.append((item["student"], general_average, failed, status, details))
    order = {"Excelencia académica": 0, "Aprobado": 1, "Con derecho a evaluación extraordinaria": 2, "Sin derecho a evaluación extraordinaria / no promovido": 3}
    rows.sort(key=lambda row: (order[row[3]], row[0]["name"].casefold()))
    status_counts = {label: sum(1 for row in rows if row[3] == label) for label in order}
    subject_stats = []
    for cls in classes:
        values = []
        failed_count = 0
        for item in students:
            scores = item["grades"].get(cls["id"], {})
            partial_values = [float(scores[p]) for p in range(1, 5) if scores.get(p) is not None]
            if partial_values:
                average = sum(partial_values) / len(partial_values)
                values.append(average)
                if average < pass_threshold and not is_formative(cls["subject_name"]):
                    failed_count += 1
        subject_stats.append((cls["subject_name"], len(values), round(sum(values) / len(values), 2) if values else 0, failed_count))
    current = settings(teacher_id)
    with db() as connection:
        group = connection.execute("SELECT name,grade,section,academic_year FROM groups WHERE id=?", (group_id,)).fetchone() if group_id else None
        teacher = connection.execute("SELECT name FROM teachers WHERE id=?", (teacher_id,)).fetchone()
    output = io.BytesIO()
    document = SimpleDocTemplate(output, pagesize=landscape(legal), rightMargin=24, leftMargin=24, topMargin=24, bottomMargin=24)
    styles = getSampleStyleSheet(); small = ParagraphStyle("promotion_small", parent=styles["Normal"], fontSize=7, leading=8)
    title = ParagraphStyle("promotion_title", parent=styles["Title"], alignment=TA_CENTER, fontName=PDF_FONT_BOLD, fontSize=15, leading=18, textColor=colors.black, spaceAfter=3)
    group_label = " ".join(str(value) for value in ((group["grade"] if group else ""), (group["name"] if group else ""), (group["section"] if group else "")) if value)
    report_title = f"ESTADÍSTICA DEL PARCIAL {report_partial}" if report_partial else "ESTADÍSTICA ANUAL DE RESULTADOS"
    story = [Paragraph(escape(current.get("school_name") or "Centro educativo"), title), Paragraph(report_title, title), Spacer(1, 6), Paragraph(escape(f"Docente: {teacher['name'] if teacher else ''} · Grupo: {group_label or 'Todos mis grupos'} · Año: {group['academic_year'] if group else ''}"), small), Paragraph(escape(f"Criterios: excelencia institucional > {excellence_threshold:g}; aprobación ≥ {pass_threshold:g}; máximo de extraordinarias: {extraordinary_limit}. Conducta y materias formativas se excluyen del conteo de aplazamiento."), small), Spacer(1, 8)]
    summary_data = [["Indicador", "Estudiantes", "% del grupo evaluado"]]
    total_students = len(rows)
    for label, count in status_counts.items():
        summary_data.append([label, str(count), f"{round(count * 100 / total_students):.0f}%" if total_students else "0%"])
    summary_data.append(["Total evaluado", str(total_students), "100%" if total_students else "0%"])
    summary_table = Table(summary_data, colWidths=[3.7*inch, 1*inch, 1.1*inch], repeatRows=1)
    summary_table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), "#1769a8"), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("GRID", (0, 0), (-1, -1), .4, colors.grey), ("ALIGN", (1, 0), (-1, -1), "CENTER"), ("FONTSIZE", (0, 0), (-1, -1), 8)]))
    story.extend([summary_table, Spacer(1, 8), Paragraph("Resultados por asignatura", styles["Heading3"])])
    data = [["No.", "Estudiante", "Promedio general", "Materias no aprobadas", "Resultado"]]
    for index, (student, average, failed, status, details) in enumerate(rows, 1):
        failed_text = "; ".join(f"{name}: {score:.0f}" for name, score in failed) or "Ninguna"
        data.append([str(index), student["name"], f"{average:.0f}", failed_text, status])
    table = Table(data, colWidths=[.4*inch, 2.2*inch, 1.1*inch, 3.4*inch, 3.1*inch], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), "#1769a8"), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("FONTNAME", (0, 0), (-1, 0), PDF_FONT_BOLD), ("GRID", (0, 0), (-1, -1), .4, colors.grey), ("FONTSIZE", (0, 0), (-1, -1), 8), ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    story.append(table); story.append(Spacer(1, 10)); story.append(Paragraph("Nota normativa: para tercero a undécimo, la normativa MINED contempla evaluación extraordinaria cuando no se alcanza el aprendizaje fundamental en una o dos asignaturas; con más asignaturas no aprobadas corresponde repetir el grado, sujeto a la modalidad y disposiciones del centro.", small))
    subject_data = [["Asignatura", "Evaluados", "Promedio", "No aprobados"]] + [[name, str(count), f"{average:.0f}", str(failed_count)] for name, count, average, failed_count in subject_stats]
    subject_table = Table(subject_data, colWidths=[3.7*inch, 1*inch, 1*inch, 1.1*inch], repeatRows=1)
    subject_table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), "#d9eaf7"), ("GRID", (0, 0), (-1, -1), .4, colors.grey), ("ALIGN", (0, 0), (-1, -1), "CENTER"), ("FONTSIZE", (0, 0), (-1, -1), 8)]))
    story.extend([Spacer(1, 10), Paragraph("Resumen por asignatura", styles["Heading3"]), subject_table])

    excellence = [row for row in rows if row[3] == "Excelencia académica"]
    if excellence:
        story.extend([Spacer(1, 12), Paragraph("Excelencias académicas institucionales", styles["Heading3"])])
        excellence_data = [["No.", "Nombre completo", "Código", "Promedio", "% del grupo"]]
        excellence_percentage = (len(excellence) * 100 / total_students) if total_students else 0
        for index, row in enumerate(excellence, 1):
            excellence_data.append([str(index), row[0]["name"], row[0]["code"] or "—", f"{row[1]:.2f}", f"{excellence_percentage:.2f}%"])
        excellence_table = Table(excellence_data, colWidths=[.4*inch, 3.1*inch, 1.2*inch, 1*inch, 1.1*inch], repeatRows=1)
        excellence_table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), "#1769a8"), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("GRID", (0, 0), (-1, -1), .4, colors.grey), ("ALIGN", (0, 0), (-1, -1), "CENTER"), ("FONTSIZE", (0, 0), (-1, -1), 8)]))
        story.append(excellence_table)
    else:
        story.extend([Spacer(1, 12), Paragraph("Excelencias académicas institucionales: no se registran estudiantes que cumplan el umbral configurado.", small)])

    detailed = [row for row in rows if row[2]]
    story.extend([Spacer(1, 12), Paragraph("Estudiantes con asignaturas no aprobadas", styles["Heading3"])])
    detail_data = [["No.", "Nombre completo", "Código", "Asignatura", "P1", "P2", "P3", "P4", "Nota final", "Situación"]]
    detail_index = 0
    for row in detailed:
        for subject_name, partial_scores, final_score in row[4]:
            if final_score < pass_threshold:
                detail_index += 1
                detail_data.append([str(detail_index), row[0]["name"], row[0]["code"] or "—", subject_name, *[f"{float(value):.0f}" if value is not None else "—" for value in partial_scores], f"{final_score:.2f}", row[3]])
    if len(detail_data) == 1:
        detail_data.append(["—", "No hay estudiantes con asignaturas no aprobadas.", "", "", "", "", "", "", "", ""])
    detail_table = Table(detail_data, colWidths=[.3*inch, 1.65*inch, .75*inch, 1.35*inch, .4*inch, .4*inch, .4*inch, .4*inch, .7*inch, 1.9*inch], repeatRows=1)
    detail_table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), "#1769a8"), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("GRID", (0, 0), (-1, -1), .35, colors.grey), ("ALIGN", (0, 0), (-1, -1), "CENTER"), ("FONTSIZE", (0, 0), (-1, -1), 7), ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    story.append(detail_table)

    with db() as connection:
        withdrawn = connection.execute("SELECT name,code,withdrawal_date,withdrawal_note FROM students WHERE group_id=? AND enrollment_status='withdrawn' ORDER BY name", (group_id,)).fetchall() if group_id else []
    story.extend([Spacer(1, 12), Paragraph("Estudiantes retirados", styles["Heading3"])])
    withdrawn_data = [["No.", "Nombre completo", "Código", "Fecha de retiro", "Motivo"]]
    withdrawn_data.extend([[str(index), row["name"], row["code"] or "—", row["withdrawal_date"] or "—", row["withdrawal_note"] or "—"] for index, row in enumerate(withdrawn, 1)])
    if len(withdrawn_data) == 1:
        withdrawn_data.append(["—", "No se registran estudiantes retirados.", "", "", ""])
    withdrawn_table = Table(withdrawn_data, colWidths=[.4*inch, 2.8*inch, 1.2*inch, 1.3*inch, 3.5*inch], repeatRows=1)
    withdrawn_table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), "#d9eaf7"), ("GRID", (0, 0), (-1, -1), .35, colors.grey), ("FONTSIZE", (0, 0), (-1, -1), 8)]))
    story.append(withdrawn_table)
    promotion_observations = Table([[Paragraph("Observaciones", small)]], colWidths=[7.6*inch], rowHeights=[.65*inch])
    promotion_observations.setStyle(TableStyle([
        ("BOX", (0,0), (-1,-1), .6, colors.HexColor("#9aa8b6")),
        ("VALIGN", (0,0), (-1,-1), "TOP"),
        ("LEFTPADDING", (0,0), (-1,-1), 8),
        ("RIGHTPADDING", (0,0), (-1,-1), 8),
        ("TOPPADDING", (0,0), (-1,-1), 8),
        ("BOTTOMPADDING", (0,0), (-1,-1), 8),
    ]))
    story.extend([Spacer(1, 16), promotion_observations, Spacer(1, 24)])
    signature_data = [["________________________________", "________________________________"], ["Firma del docente", "Sello de Dirección"]]
    signature_table = Table(signature_data, colWidths=[3.8*inch, 3.8*inch], hAlign="CENTER")
    signature_table.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "CENTER"), ("FONTSIZE", (0, 0), (-1, -1), 8), ("TOPPADDING", (0, 0), (-1, 0), 4)]))
    story.append(signature_table)
    def promotion_page(canvas, page_doc):
        draw_standard_pdf_header(canvas, page_doc, current.get("school_name") or "Centro educativo", group["academic_year"] if group else (current.get("academic_year") or datetime.now().year))
    document.build(story, onFirstPage=promotion_page, onLaterPages=promotion_page); output.seek(0)
    filename = f"estadistica-parcial-{report_partial}.pdf" if report_partial else "estadistica-anual-resultados.pdf"
    return send_file(output, mimetype="application/pdf", as_attachment=True, download_name=filename)


@app.route("/certificates", methods=["GET", "POST"])
@report_access_required
def certificates():
    teacher_id = session.get("teacher_id")
    with db() as connection:
        if teacher_is_admin(teacher_id) or teacher_is_secretary(teacher_id):
            students = connection.execute("SELECT s.*, g.name AS group_name FROM students s LEFT JOIN groups g ON g.id=s.group_id ORDER BY g.name,s.name").fetchall()
        else:
            students = connection.execute(
                "SELECT DISTINCT s.*, g.name AS group_name FROM students s LEFT JOIN groups g ON g.id=s.group_id "
                "LEFT JOIN student_classes sc ON sc.student_id=s.id LEFT JOIN classes c ON c.id=sc.class_id "
                "WHERE g.teacher_id=? OR s.teacher_id=? OR c.teacher_id=? ORDER BY g.name,s.name",
                (teacher_id, teacher_id, teacher_id),
            ).fetchall()
        selected_student_id = request.form.get("student_id", type=int) or request.args.get("student_id", type=int)
        selected_student = next((row for row in students if row["id"] == selected_student_id), None)
        subjects = get_teacher_subjects_for_student(selected_student_id, teacher_id) if selected_student else []
    if request.method == "POST":
        if not selected_student:
            flash("Selecciona un estudiante válido.", "error")
            return redirect(url_for("certificates"))
        subject_ids = []
        for value in request.form.getlist("subject_id"):
            try:
                subject_ids.append(int(value))
            except (TypeError, ValueError):
                continue
        return make_certificate_pdf(selected_student_id, subject_ids, requested_partials(request.form, default_all=False), request.form.get("include_average") == "1", request.form.get("format", "formal") == "formal")
    return render_template("certificates.html", students=students, selected_student=selected_student, subjects=subjects)


@app.route('/academic-structure', methods=['GET', 'POST'])
@admin_required
def academic_structure():
    if request.method == 'POST':
        kind = request.form.get('kind')
        action = request.form.get('action')
        try:
            with db() as connection:
                if action == 'update_section':
                    section_id = request.form.get('section_id', type=int)
                    if not section_id:
                        raise ValueError('Debe indicar la sección que desea editar.')
                    name = request.form.get('name', '').strip()
                    shift_value = clean_choice(request.form.get('shift'), SHIFT_OPTIONS, 'Matutino')
                    academic_year_id = request.form.get('academic_year_id', type=int)
                    grade_id = request.form.get('grade_id', type=int)
                    teacher_guide_id = request.form.get('teacher_guide_id', type=int) or None
                    if not name:
                        raise ValueError('El nombre de la sección es obligatorio.')
                    connection.execute(
                        'UPDATE sections SET academic_year_id=?, grade_id=?, name=?, shift=?, teacher_guide_id=? WHERE id=?',
                        (academic_year_id, grade_id, name, shift_value, teacher_guide_id, section_id)
                    )
                elif action == 'delete_section':
                    section_id = request.form.get('section_id', type=int)
                    if not section_id:
                        raise ValueError('Debe indicar la sección que desea eliminar.')
                    connection.execute('DELETE FROM sections WHERE id=?', (section_id,))
                elif action == 'update_grade':
                    grade_id = request.form.get('grade_id', type=int)
                    level_value = clean_choice(request.form.get('level'), LEVEL_OPTIONS, 'Primaria')
                    connection.execute('UPDATE grades SET name=?, code=?, level=? WHERE id=?', (request.form.get('name','').strip(), request.form.get('code','').strip(), level_value, grade_id))
                elif action == 'update_year':
                    year_id = request.form.get('year_id', type=int)
                    year_value = int(request.form['year'])
                    existing_year = connection.execute('SELECT id FROM academic_years WHERE year=? AND id!=?', (year_value, year_id)).fetchone()
                    if existing_year:
                        raise ValueError(f'El año lectivo {year_value} ya existe.')
                    connection.execute('UPDATE academic_years SET year=?, start_date=?, end_date=?, status=? WHERE id=?', (year_value, request.form.get('start_date',''), request.form.get('end_date',''), request.form.get('status','open'), year_id))
                elif kind == 'structure':
                    year_value = int(request.form['year'])
                    existing_year = connection.execute('SELECT id FROM academic_years WHERE year=?', (year_value,)).fetchone()
                    if not existing_year:
                        connection.execute('INSERT INTO academic_years(year,start_date,end_date,status) VALUES(?,?,?,?)', (year_value, request.form.get('start_date',''), request.form.get('end_date',''), request.form.get('status','open')))
                    year_id = connection.execute('SELECT id FROM academic_years WHERE year=?', (year_value,)).fetchone()['id']
                    level_value = clean_choice(request.form.get('level'), LEVEL_OPTIONS, 'Primaria')
                    shift_value = clean_choice(request.form.get('shift'), SHIFT_OPTIONS, 'Matutino')
                    connection.execute('INSERT OR IGNORE INTO grades(name,code,level) VALUES(?,?,?)', (request.form['grade_name'].strip(), request.form['grade_code'].strip(), level_value))
                    grade_id = connection.execute('SELECT id FROM grades WHERE code=?', (request.form['grade_code'].strip(),)).fetchone()['id']
                    connection.execute('INSERT INTO sections(academic_year_id,grade_id,name,shift,teacher_guide_id) VALUES(?,?,?,?,?)', (year_id, grade_id, request.form['section_name'].strip(), shift_value, request.form.get('teacher_guide_id') or None))
                elif kind == 'year':
                    year_value = int(request.form['year'])
                    existing_year = connection.execute('SELECT id FROM academic_years WHERE year=?', (year_value,)).fetchone()
                    if existing_year:
                        raise ValueError(f'El año lectivo {year_value} ya existe.')
                    connection.execute('INSERT INTO academic_years(year,start_date,end_date,status) VALUES(?,?,?,?)', (year_value, request.form.get('start_date',''), request.form.get('end_date',''), request.form.get('status','open')))
                elif kind == 'grade':
                    level_value = clean_choice(request.form.get('level'), LEVEL_OPTIONS, 'Primaria')
                    connection.execute('INSERT INTO grades(name,code,level) VALUES(?,?,?)', (request.form['name'].strip(), request.form['code'].strip(), level_value))
                elif kind == 'section':
                    shift_value = clean_choice(request.form.get('shift'), SHIFT_OPTIONS, 'Matutino')
                    connection.execute('INSERT INTO sections(academic_year_id,grade_id,name,shift,teacher_guide_id) VALUES(?,?,?,?,?)', (request.form['academic_year_id'], request.form['grade_id'], request.form['name'].strip(), shift_value, request.form.get('teacher_guide_id') or None))
                else:
                    raise ValueError('Tipo inválido')
            if action == 'delete_section':
                flash('Sección eliminada.', 'success')
            elif action in ('update_section', 'update_grade', 'update_year'):
                flash('Registro académico actualizado.', 'success')
            else:
                flash('Registro académico creado.', 'success')
        except (sqlite3.IntegrityError, ValueError) as error:
            error_text = str(error)
            if 'academic_years' in error_text or 'year' in error_text.lower() and 'unique' in error_text.lower():
                year_value = request.form.get('year', '').strip()
                message = f'El año lectivo {year_value} ya existe.' if year_value else 'El año lectivo ya existe.'
            elif 'sections' in error_text and 'UNIQUE' in error_text.upper():
                message = 'Esa sección ya existe para el año y grado seleccionados.'
            else:
                message = str(error)
            flash(f'No se pudo guardar: {message}', 'error')
        return redirect(url_for('academic_structure'))
    with db() as connection:
        years = connection.execute('SELECT * FROM academic_years ORDER BY year DESC').fetchall()
        grades = connection.execute('SELECT * FROM grades WHERE active=1 ORDER BY name').fetchall()
        guides = connection.execute('SELECT id,name FROM teachers WHERE is_admin=0 ORDER BY name').fetchall()
        sections = connection.execute('SELECT s.*, ay.year, g.name AS grade_name, t.name AS guide_name FROM sections s JOIN academic_years ay ON ay.id=s.academic_year_id JOIN grades g ON g.id=s.grade_id LEFT JOIN teachers t ON t.id=s.teacher_guide_id WHERE s.active=1 ORDER BY ay.year DESC, g.name, s.name').fetchall()
    return render_template('academic_structure_v4.html', years=years, grades=grades, guides=guides, sections=sections, shift_options=SHIFT_OPTIONS, level_options=LEVEL_OPTIONS)


@app.get('/academic-structure/mined-reference')
@admin_required
def mined_reference():
    return render_template('mined_reference.html')


@app.route('/subject-catalog', methods=['GET', 'POST'])
@admin_required
def subject_catalog():
    if request.method == 'POST':
        action = request.form.get('action')
        subject_id = request.form.get('subject_id')
        try:
            with db() as connection:
                if action == 'replace':
                    old = connection.execute('SELECT name FROM subject_catalog WHERE id=?', (request.form['subject_id'],)).fetchone()
                    connection.execute('UPDATE subject_catalog SET code=?,name=?,area=?,description=?,updated_at=CURRENT_TIMESTAMP WHERE id=?', (request.form['code'].strip(), request.form['name'].strip(), request.form.get('area','').strip(), request.form.get('description','').strip(), request.form['subject_id']))
                    if old:
                        connection.execute('UPDATE subjects SET name=? WHERE name=?', (request.form['name'].strip(), old['name']))
                elif action == 'create':
                    connection.execute('INSERT INTO subject_catalog(code,name,area,description) VALUES(?,?,?,?)', (request.form['code'].strip(), request.form['name'].strip(), request.form.get('area','').strip(), request.form.get('description','').strip()))
                elif action == 'update':
                    old = connection.execute('SELECT name FROM subject_catalog WHERE id=?', (subject_id,)).fetchone()
                    connection.execute('UPDATE subject_catalog SET code=?,name=?,area=?,description=?,updated_at=CURRENT_TIMESTAMP WHERE id=?', (request.form['code'].strip(), request.form['name'].strip(), request.form.get('area','').strip(), request.form.get('description','').strip(), subject_id))
                    if old:
                        connection.execute('UPDATE subjects SET name=? WHERE name=?', (request.form['name'].strip(), old['name']))
                elif action == 'toggle':
                    connection.execute('UPDATE subject_catalog SET active=CASE active WHEN 1 THEN 0 ELSE 1 END,updated_at=CURRENT_TIMESTAMP WHERE id=?', (subject_id,))
                elif action == 'delete':
                    refs = connection.execute('SELECT (SELECT COUNT(*) FROM academic_offerings WHERE subject_id=?) + (SELECT COUNT(*) FROM section_subjects ss JOIN academic_offerings ao ON ao.id=ss.academic_offering_id WHERE ao.subject_id=?) AS n', (subject_id, subject_id)).fetchone()['n']
                    if refs:
                        raise ValueError('La asignatura tiene referencias académicas; desactívala en lugar de eliminarla.')
                    connection.execute('DELETE FROM subject_catalog WHERE id=?', (subject_id,))
            flash('Catálogo actualizado.', 'success')
        except sqlite3.IntegrityError:
            with db() as connection:
                duplicate = connection.execute('SELECT * FROM subject_catalog WHERE code=? COLLATE NOCASE OR name=? COLLATE NOCASE LIMIT 1', (request.form.get('code','').strip(), request.form.get('name','').strip())).fetchone()
            return render_template('subject_catalog_v3.html', subjects=_catalog_rows(), duplicate=duplicate, attempted=dict(request.form)), 409
        except (sqlite3.IntegrityError, ValueError) as error:
            flash(f'No se pudo guardar: {error}', 'error')
        return redirect(url_for('subject_catalog'))
    return render_template('subject_catalog_v3.html', subjects=_catalog_rows())


def _catalog_rows():
    with db() as connection:
        rows = connection.execute('SELECT * FROM subject_catalog ORDER BY active DESC, id').fetchall()
    return sorted(rows, key=lambda row: (not row["active"], mined_subject_order(row["name"])))


def pdf_cell(value, style):
    text = escape(str(value if value is not None else "")).replace("\n", "<br/>")
    return Paragraph(text, style)


def make_pdf(student_ids, selected_partials, selected_class_ids=None, conduct_options=None, final_format=False):
    conduct_options = conduct_options or {
        "include": True,
        "fields": set(CONDUCT_DETAIL_FIELDS),
    }
    teacher_id = session.get("teacher_id")
    if not student_ids or any(not teacher_can_access_student(student_id, teacher_id) for student_id in student_ids):
        return "Estudiante no encontrado", 404
    # Asegura que las asignaturas nuevas del catálogo/clases existan también
    # en la fuente que usa la boleta, aunque aún no tengan calificaciones.
    sync_approved_subjects()
    with db() as connection:
        placeholders = ",".join("?" for _ in student_ids)
        students = connection.execute(
            f"SELECT s.*, g.name AS group_name, g.grade AS group_grade, g.section AS group_section, g.academic_year AS group_year, g.teacher_id AS group_teacher_id FROM students s LEFT JOIN groups g ON g.id=s.group_id WHERE s.id IN ({placeholders}) ORDER BY s.name",
            tuple(student_ids)).fetchall()
        subject_rows = connection.execute("SELECT id, name FROM subjects").fetchall()
        conduct_rows = connection.execute("SELECT * FROM conduct_evaluations WHERE student_id IN ({})".format(placeholders), tuple(student_ids)).fetchall()
        class_subjects_by_student = {}
        if selected_class_ids is not None:
            class_rows = []
            if selected_class_ids:
                class_placeholders = ",".join("?" for _ in selected_class_ids)
                class_rows = connection.execute(
                    f"""
                    SELECT sc.student_id, c.id AS class_id, c.subject_id
                    FROM student_classes sc
                    JOIN classes c ON c.id=sc.class_id
                    WHERE sc.student_id IN ({placeholders})
                      AND c.id IN ({class_placeholders})
                    """,
                    (*student_ids, *selected_class_ids),
                ).fetchall()
            found_class_ids = {row["class_id"] for row in class_rows}
            if found_class_ids != set(selected_class_ids):
                return "Clase no encontrada", 404
            for row in class_rows:
                class_subjects_by_student.setdefault(row["student_id"], set()).add(row["subject_id"])
    if not students: return "Estudiante no encontrado", 404
    subject_names = {row["id"]: row["name"] for row in subject_rows}
    conduct_by_student = {}
    for row in conduct_rows:
        conduct_by_student.setdefault(row["student_id"], {})[row["partial"]] = dict(row)
    fallback_settings = settings(); output = io.BytesIO()
    page_size = landscape(A4) if final_format else landscape(letter)
    margin = .28 * inch if final_format else .45 * inch
    document = SimpleDocTemplate(output, pagesize=page_size, rightMargin=margin, leftMargin=margin, topMargin=.32*inch if final_format else .4*inch, bottomMargin=.32*inch if final_format else .4*inch)
    styles = getSampleStyleSheet()
    for style in styles.byName.values():
        style.fontName = PDF_FONT
    styles["Title"].fontName = PDF_FONT_BOLD
    styles["Heading2"].fontName = PDF_FONT_BOLD
    styles["Heading3"].fontName = PDF_FONT_BOLD
    center_style = ParagraphStyle("center", parent=styles["Normal"], alignment=TA_CENTER)
    story = []
    available_width = page_size[0] - document.leftMargin - document.rightMargin
    cell_style = ParagraphStyle("pdf_cell", parent=styles["Normal"], fontSize=5.4 if final_format else 7, leading=6.1 if final_format else 8, splitLongWords=1)
    centered_cell_style = ParagraphStyle("pdf_centered_cell", parent=cell_style, alignment=TA_CENTER)
    header_cell_style = ParagraphStyle("pdf_header_cell", parent=centered_cell_style, fontName=PDF_FONT_BOLD, fontSize=5.2 if final_format else 7, leading=5.8 if final_format else 8, textColor="white")
    materia_header_style = ParagraphStyle("materia_header", parent=header_cell_style, fontSize=9 if final_format else 8, leading=10 if final_format else 9)
    header_style = TableStyle([("BACKGROUND", (0,0), (-1,0), "#17365d"), ("TEXTCOLOR", (0,0), (-1,0), "white"), ("GRID", (0,0), (-1,-1), .5, "#b7c3d0"), ("ALIGN", (0,0), (-1,0), "LEFT"), ("ALIGN", (1,1), (-1,-1), "CENTER"), ("VALIGN", (0,0), (-1,-1), "MIDDLE"), ("FONTSIZE", (0,0), (-1,-1), 8), ("PADDING", (0,0), (-1,-1), 5)])
    for index, student in enumerate(students):
        if index: story.append(PageBreak())
        # La boleta identifica al docente guía del grupo, no al usuario que la imprime.
        current = settings(student["group_teacher_id"]) if student["group_teacher_id"] else fallback_settings
        logo_path = os.path.join(UPLOAD_DIR, current["logo_filename"]) if current["logo_filename"] else ""
        partials_by_subject, total = summary(student)
        selected_subject_ids = class_subjects_by_student.get(student["id"], set()) if selected_class_ids is not None else None
        if selected_subject_ids is not None:
            partials_by_subject = {
                subject_id: data for subject_id, data in partials_by_subject.items()
                if subject_id in selected_subject_ids
            }
        report_subject_ids = (
            selected_subject_ids if selected_subject_ids is not None
            else set(subject_names) | set(partials_by_subject)
        )
        # Conducta tiene una sección propia en la boleta; no debe repetirse
        # como si fuera una asignatura dentro de la matriz académica.
        report_subject_ids = {
            subject_id for subject_id in report_subject_ids
            if subject_id is None or subject_names.get(subject_id, "").strip().casefold() != "conducta"
        }
        subject_names_list = sorted({subject_names.get(sid, "General") if sid else "General" for sid in report_subject_ids})
        subject_label = ", ".join(subject_names_list) if subject_names_list else "Sin materias registradas"
        partials_label = ", ".join(partial_name(p) for p in selected_partials) if selected_partials else "Ningún parcial"
        report_title = ParagraphStyle("report_title", parent=styles["Heading2"], alignment=TA_CENTER, fontName=PDF_FONT_BOLD, fontSize=14 if final_format else 16, leading=17 if final_format else 19)
        title_text = "BOLETÍN DE EVALUACIÓN" if final_format else "BOLETÍN (REPORTE ACADÉMICO)"
        if not final_format:
            story += [Paragraph(current["school_name"], styles["Title"]), Paragraph(title_text, report_title), Paragraph(f"Docente: {current['teacher_name']} · Grupo: {student['group_name'] or current['group_name']} · Estudiante: {student['name']} · Código: {student['code']}", styles["Normal"]), Paragraph(f"Materias: {subject_label}", styles["Normal"]), Paragraph(f"Parciales incluidos: {partials_label}", styles["Normal"]), Spacer(1, 10)]
        conduct_entries = conduct_by_student.get(student["id"], {})
        if not conduct_entries and student["conduct_score"] is not None:
            conduct_entries[1] = {"quantitative": student["conduct_score"], "qualitative": student["conduct"] or "Sin registrar", "criteria": student["conduct_criteria"], "incidents": student["conduct_incidents"], "observations": student["observations"]}
        conduct_fields = [
            (key, ("CN" if final_format and key == "quantitative" else "CL" if final_format and key == "qualitative" else CONDUCT_DETAIL_FIELDS[key][0]), CONDUCT_DETAIL_FIELDS[key][1])
            for key in CONDUCT_DETAIL_FIELDS
            if key in conduct_options["fields"]
        ]
        conduct_detail_keys = {key for key, _, _ in conduct_fields}
        has_conduct_details = any(
            str(entry.get(key) or "").strip()
            for entry in conduct_entries.values()
            for key in conduct_detail_keys
        )
        conduct_data = [[pdf_cell("Parcial", header_cell_style)] + [pdf_cell(label, header_cell_style) for _, label, _ in conduct_fields]]
        for partial in selected_partials:
            entry = conduct_entries.get(partial, {})
            conduct_values = {
                "quantitative": f"{entry['quantitative']:.0f} / 100" if entry.get("quantitative") is not None else "SC",
                "qualitative": qualitative_learning_label(entry.get("quantitative")) if entry.get("quantitative") is not None else "SC",
                "criteria": entry.get("criteria") or "Sin registrar",
                "incidents": entry.get("incidents") or "Ninguno registrado",
                "observations": entry.get("observations") or "Sin observaciones",
            }
            conduct_data.append(
                [pdf_cell(partial_name(partial), centered_cell_style)]
                + [pdf_cell(conduct_values[key], cell_style) for key, _, _ in conduct_fields]
            )
        # Matriz MINED: cada corte tiene cuantitativa y cualitativa en columnas
        # paralelas; los semestres y el cierre anual también se promedian.
        report_partials = selected_partials
        include_conduct = bool(
            conduct_options["include"]
            and conduct_options["fields"]
            and report_partials
            and report_subject_ids
        )
        final_label = "Nota final" if report_partials == list(PARTIALS) else "Promedio incluido"
        summary_data = [
            ["MATERIA"] + [item for partial in report_partials for item in (partial_name(partial), "")] + [final_label, ""],
            [""] + [item for _ in report_partials for item in (("CN" if final_format else "Cuantitativa"), ("CL" if final_format else "Cualitativa"))] + [("CN" if final_format else "Cuantitativa"), ("CL" if final_format else "Cualitativa")],
        ]
        detail_data = [["Materia", "Parcial", "Evaluación", "Nota", "Fecha"]]
        extraordinary = [["Materia", "Parcial", "Tipo", "Fecha", "Nota / 40"]]
        selected_total = 0.0
        selected_grade_count = 0
        # La boleta debe incluir todo el catálogo de asignaturas, aunque aún
        # no existan registros de calificación para el estudiante.
        subject_ids = sorted(
            report_subject_ids,
            key=lambda sid: mined_subject_order(subject_names.get(sid, "General")),
        )
        for sid in subject_ids:
            subject_data = partials_by_subject.get(sid, {"partials": {}})
            subject_name = subject_names.get(sid, "General") if sid else "General"
            subject_values = {}
            for p in sorted(subject_data["partials"]):
                row = subject_data["partials"][p]
                subject_values[p] = row["result"]
                if p in selected_partials:
                    selected_total += row["result"]
                    selected_grade_count += 1
                if p not in report_partials:
                    continue
                recovery = f"{row['recovery_score']:.0f}" if row.get("recovery_type") else "-"
                for i in range(1, 7):
                    detail_data.append([subject_name, partial_name(p), f"Trabajo {i}", f"{row[f'work{i}']:.0f} / 10", row.get(f"work{i}_date") or "-"])
                detail_data.append([subject_name, partial_name(p), "Examen original", f"{row['exam']:.0f} / 40", row.get("exam_date") or "-"])
                if row.get("recovery_type"):
                    detail_data.append([subject_name, partial_name(p), row["recovery_type"], f"{row['recovery_score']:.0f} / 40", row.get("recovery_date") or "-"])
                    extraordinary.append([subject_name, partial_name(p), row["recovery_type"], row.get("recovery_date") or "-", f"{row['recovery_score']:.0f}"])
                detail_data.append([subject_name, partial_name(p), "Examen aplicado", f"{applied_exam(row):.0f} / 40", row.get("exam_date") or row.get("recovery_date") or "-"])
                detail_data.append([subject_name, partial_name(p), "Nota final del parcial", f"{row['result']:.0f} / 100", "-"])
            final_values = [subject_values[p] for p in report_partials if p in subject_values]
            final_value = sum(final_values) / len(final_values) if final_values else None
            row_data = [subject_name]
            for value in [*(subject_values.get(p) for p in report_partials), final_value]:
                row_data.extend([f"{value:.0f}" if value is not None else "SC", qualitative_learning_label(value) if value is not None else "SC"])
            summary_data.append(row_data)
        if len(summary_data) == 2:
            summary_data.append(["-"] + ["-"] * (2 * (len(report_partials) + 1)))
            detail_data.append(["-", "-", "Sin registros", "-", "-"])
        if include_conduct and conduct_options["fields"] & {"quantitative", "qualitative"}:
            conduct_row = ["Conducta (desempeño personal y ciudadano)"]
            conduct_scores = []
            for partial in report_partials:
                entry = conduct_entries.get(partial, {})
                if entry.get("quantitative") is not None:
                    conduct_scores.append(float(entry["quantitative"]))
                quantitative = f"{entry['quantitative']:.0f}" if entry.get("quantitative") is not None else "SC"
                qualitative = qualitative_learning_label(entry.get("quantitative")) if entry.get("quantitative") is not None else "Sin valoración"
                conduct_row.extend([
                    quantitative if "quantitative" in conduct_options["fields"] else "-",
                    qualitative if "qualitative" in conduct_options["fields"] else "-",
                ])
            final_conduct_score = sum(conduct_scores) / len(conduct_scores) if conduct_scores else None
            conduct_row.extend([
                f"{final_conduct_score:.0f}" if "quantitative" in conduct_options["fields"] and final_conduct_score is not None else "-",
                qualitative_learning_label(final_conduct_score)
                if "qualitative" in conduct_options["fields"] and final_conduct_score is not None else "-",
            ])
            summary_data.append(conduct_row)
        conduct_width_weights = [.85] + [width for _, _, width in conduct_fields]
        conduct_width_total = sum(conduct_width_weights)
        conduct_table_width = available_width / 2 - 32 if final_format else available_width
        conduct_table = Table(
            conduct_data,
            colWidths=[conduct_table_width * weight / conduct_width_total for weight in conduct_width_weights],
        )
        conduct_table.setStyle(header_style)
        conduct_table.hAlign = "CENTER"
        summary_subcolumns = 2 * (len(report_partials) + 1)
        summary_subject_width = 1.9 * inch if final_format else 2.0 * inch
        summary_table_width = available_width / 2 - 32 if final_format else available_width
        summary_widths = [summary_subject_width] + [
            (summary_table_width - summary_subject_width) / summary_subcolumns
        ] * summary_subcolumns
        summary_cells = [
            [
                pdf_cell(
                    value,
                    materia_header_style if row_index == 0 and column_index == 0 else header_cell_style if row_index == 0 else
                    (cell_style if column_index == 0 and row_index > 1 else centered_cell_style),
                )
                for column_index, value in enumerate(row)
            ]
            for row_index, row in enumerate(summary_data)
        ]
        summary_table = Table(summary_cells, colWidths=summary_widths)
        header_spans = [("SPAN", (0, 0), (0, 1))]
        for partial_index in range(len(report_partials) + 1):
            column = 1 + partial_index * 2
            header_spans.append(("SPAN", (column, 0), (column + 1, 0)))
        summary_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), "#17365d"), ("TEXTCOLOR", (0, 0), (-1, 0), "white"),
            ("BACKGROUND", (0, 1), (-1, 1), "#dbe7f3"), ("TEXTCOLOR", (0, 1), (-1, 1), "#17365d"),
            *header_spans,
            ("ALIGN", (0, 0), (0, 0), "CENTER"), ("VALIGN", (0, 0), (0, 0), "TOP"),
            ("BACKGROUND", (0, 0), (0, 0), "#17365d"), ("VALIGN", (0, 0), (0, 0), "MIDDLE"),
            ("TOPPADDING", (0, 0), (0, 0), 6), ("BOTTOMPADDING", (0, 0), (0, 0), 6),
            ("GRID", (0, 0), (-1, -1), .4, "#b7c3d0"), ("ALIGN", (1, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("FONTSIZE", (0, 0), (-1, -1), 6), ("PADDING", (0, 0), (-1, -1), 3),
        ]))
        summary_table.hAlign = "CENTER"
        detail_width_weights = [2.0, 1.2, 2.0, 1.4, 1.4]
        detail_widths = [available_width * weight / sum(detail_width_weights) for weight in detail_width_weights]
        detail_cells = [
            [pdf_cell(value, header_cell_style if row_index == 0 else centered_cell_style) for value in row]
            for row_index, row in enumerate(detail_data)
        ]
        detail_table = Table(detail_cells, colWidths=detail_widths); detail_table.setStyle(header_style)
        extraordinary_width_weights = [1.6, 1.1, 2.0, 1.5, 1.2]
        extraordinary_widths = [available_width * weight / sum(extraordinary_width_weights) for weight in extraordinary_width_weights]
        extraordinary_cells = [
            [pdf_cell(value, header_cell_style if row_index == 0 else centered_cell_style) for value in row]
            for row_index, row in enumerate(extraordinary)
        ]
        extraordinary_table = Table(extraordinary_cells, colWidths=extraordinary_widths); extraordinary_table.setStyle(header_style)
        rules = "Referencia MINED: dos cortes por semestre y cuatro cortes anuales. La nota final del año promedia los cuatro cortes registrados; el promedio mostrado considera los parciales incluidos. Equivalencias: AA (90–100), AS (76–89), AF (60–75) y AI (menos de 60). En este sistema, cada trabajo vale 0–10, el examen vale 0–40 y la nota del corte es acumulado + examen aplicado."
        if include_conduct and conduct_fields and has_conduct_details:
            rules += " La conducta aparece una sola vez en la tabla principal; sus criterios, incidentes y observaciones solo se muestran cuando fueron registrados. Se registra cualitativamente como desempeño personal y ciudadano."
        maximum_total = selected_grade_count * 100
        average_text = f"{selected_total / selected_grade_count:.0f} / 100" if selected_grade_count else "SC"
        if final_format:
            panel_style = ParagraphStyle("panel", parent=styles["Normal"], fontSize=8, leading=10, alignment=TA_LEFT, textColor="#26384a")
            panel_title = ParagraphStyle("panel_title", parent=styles["Heading2"], fontSize=11, leading=13, alignment=TA_CENTER, textColor="#12385b", spaceAfter=6)
            panel_center_title = panel_title
            panel_small = ParagraphStyle("panel_small", parent=panel_style, fontSize=7, leading=8.5, alignment=TA_LEFT)
            panel_center_style = ParagraphStyle("panel_center", parent=panel_style, alignment=TA_CENTER)
            signature_header_style = ParagraphStyle("signature_header", parent=header_cell_style, fontSize=5.2, leading=6)
            def panel(items):
                return [Spacer(1, 5), *items, Spacer(1, 5)]
            cover_items = [
                Paragraph(current["school_name"], styles["Title"]),
                Spacer(1, 8),
            ]
            if logo_path and os.path.isfile(logo_path):
                cover_logo = PDFImage(logo_path, width=.70*inch, height=.70*inch, kind="proportional")
                cover_logo.hAlign = "CENTER"
                logo_box = Table([[cover_logo]], colWidths=[available_width / 2 - 32], rowHeights=[.78*inch])
                logo_box.setStyle(TableStyle([
                    ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ]))
                logo_box.hAlign = "CENTER"
                cover_items.extend([logo_box, Spacer(1, 6)])
            cover_items.extend([
                Spacer(1, 20), Paragraph("BOLETÍN DE EVALUACIÓN", panel_title),
                Paragraph("Documento académico anual", panel_center_style), Spacer(1, 20),
                Paragraph(student["name"], ParagraphStyle("student_name", parent=panel_title, fontSize=16, alignment=TA_CENTER)),
                Paragraph(f"Código: {student['code']}", panel_center_style),
                Paragraph(f"Grupo: {student['group_name'] or current['group_name']}", panel_center_style),
                Spacer(1, 24), Paragraph("Año lectivo: " + str(student["group_year"] or datetime.now().year), panel_center_style),
            ])
            cover = panel(cover_items)
            panel_content_width = available_width / 2 - 32
            tutor_signatures = Table([
                [Paragraph("CORTE", signature_header_style), Paragraph("DOCENTE GUÍA", signature_header_style), Paragraph("PADRE, MADRE O TUTOR", signature_header_style), Paragraph("ESTUDIANTE", signature_header_style)],
                *[[Paragraph(partial_name(partial), panel_small), Paragraph("", centered_cell_style), Paragraph("", centered_cell_style), Paragraph("", centered_cell_style)] for partial in PARTIALS],
            ], colWidths=[.75 * inch, 1.45 * inch, 1.45 * inch, 1.45 * inch], rowHeights=[28, 34, 34, 34, 34])
            tutor_signatures.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), "#17365d"), ("TEXTCOLOR", (0, 0), (-1, 0), "white"),
                ("GRID", (0, 0), (-1, -1), .45, "#aebdcd"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ALIGN", (1, 1), (-1, -1), "CENTER"), ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]))
            tutor_signatures.hAlign = "CENTER"
            panel_content_width = available_width / 2 - 32
            tutor_width = panel_content_width
            tutor_side = max((panel_content_width - tutor_width) / 2, 0)
            tutor_signatures_block = Table(
                [[None, tutor_signatures, None]],
                colWidths=[tutor_side, tutor_width, tutor_side],
                style=TableStyle([
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ]),
            )
            tutor_signatures_block.hAlign = "CENTER"
            identity = panel([
                Paragraph("BOLETA ESCOLAR", ParagraphStyle("boleta_title", parent=styles["Title"], alignment=TA_CENTER, fontName=PDF_FONT_BOLD, fontSize=16, leading=18, textColor="#12385b", spaceAfter=6)),
                Paragraph("INFORMACIÓN GENERAL", panel_center_title),
                Paragraph(f"Centro educativo: {current['school_name']}", panel_center_style),
                Paragraph(f"Docente guía: {current['teacher_name']}", panel_center_style),
                Paragraph(f"Estudiante: {student['name']}", panel_center_style),
                Paragraph(f"Código: {student['code']} · Grupo: {student['group_name'] or current['group_name']}", panel_center_style),
                Paragraph(f"Grado: {student['group_grade'] or 'NR'} · Sección: {student['group_section'] or 'NR'}", panel_center_style),
                Paragraph("Turno: NR · Departamento: NR", panel_center_style),
                Paragraph("Municipio: NR · Nº de matrícula: " + str(student['code']), panel_center_style),
                Paragraph(f"Año lectivo: {student['group_year'] or datetime.now().year} · Corte: {partials_label}", panel_center_style),
                Spacer(1, 10), Paragraph("FIRMAS", panel_title),
                tutor_signatures_block,
                Spacer(1, 12), Paragraph("Parciales incluidos", panel_title),
                Paragraph(partials_label, panel_center_style), Spacer(1, 12),
                Paragraph("PROMEDIO GLOBAL", panel_title), Paragraph(average_text, panel_center_style),
                Paragraph(f"Promedio: {average_text}", panel_center_style),
            ])
            academic = panel([Paragraph("EVALUACIÓN ACADÉMICA", panel_title), summary_table])
            conduct_panel = panel([Paragraph("CONDUCTA Y VALORACIÓN", panel_title)])
            if include_conduct and conduct_fields and has_conduct_details:
                conduct_panel += [Paragraph("Desempeño personal y ciudadano", panel_small), conduct_table]
            else:
                conduct_panel += [Paragraph("Sin valoración de conducta registrada en los parciales seleccionados.", panel_style)]
            scale_table = Table([
                [Paragraph("ESCALA", header_cell_style), Paragraph("CUANTITATIVA", header_cell_style), Paragraph("CUALITATIVA", header_cell_style)],
                [Paragraph("Aprendizaje Avanzado", panel_small), Paragraph("90–100", centered_cell_style), Paragraph("AA", centered_cell_style)],
                [Paragraph("Aprendizaje Satisfactorio", panel_small), Paragraph("76–89", centered_cell_style), Paragraph("AS", centered_cell_style)],
                [Paragraph("Aprendizaje Fundamental", panel_small), Paragraph("60–75", centered_cell_style), Paragraph("AF", centered_cell_style)],
                [Paragraph("Aprendizaje Inicial", panel_small), Paragraph("Menos de 60", centered_cell_style), Paragraph("AI", centered_cell_style)],
            ], colWidths=[1.45 * inch, 1.05 * inch, 1.05 * inch])
            scale_table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), "#17365d"), ("TEXTCOLOR", (0, 0), (-1, 0), "white"),
                ("BACKGROUND", (0, 1), (-1, -1), "#f7f9fc"), ("GRID", (0, 0), (-1, -1), .45, "#aebdcd"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("ALIGN", (1, 0), (-1, -1), "CENTER"),
                ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]))
            scale_table.hAlign = "CENTER"
            scale_width = 3.6 * inch
            scale_side = max((panel_content_width - scale_width) / 2, 0)
            scale_table_block = Table(
                [[None, scale_table, None]],
                colWidths=[scale_side, scale_width, scale_side],
                style=TableStyle([
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ]),
            )
            scale_table_block.hAlign = "CENTER"
            cover[9:9] = [Spacer(1, 10), Paragraph("ESCALAS Y EQUIVALENCIAS", panel_title), scale_table_block]
            notes = panel([
                Paragraph("OBSERVACIONES Y CIERRE", panel_title),
                Paragraph(f"Criterios evaluativos: {current['evaluation_criteria'] or 'No registrados'}", panel_center_style),
                Spacer(1, 8), Paragraph("NOMENCLATURA", panel_title),
                Paragraph("CN = cuantitativa · CL = cualitativa · SC = sin calificación · NR = no registrado", panel_style),
                Spacer(1, 12), Paragraph("REFERENCIA DE EVALUACIÓN", panel_title),
                Paragraph("El boletín informa a la familia los resultados de aprendizaje alcanzados en cada corte evaluativo y orienta el seguimiento de logros y dificultades.", panel_small),
                Spacer(1, 8),
                Paragraph("Dos cortes por semestre y cuatro cortes anuales. La nota final del año promedia los cuatro cortes registrados; el promedio mostrado considera los parciales incluidos.", panel_small),
                Spacer(1, 8), Paragraph("CÁLCULO DE LA NOTA", panel_title),
                Paragraph("Cada trabajo vale 0–10 puntos, el examen vale 0–40 y la nota del corte es el acumulado más el examen aplicado.", panel_small),
                Spacer(1, 8), Paragraph("CONDUCTA", panel_title),
                Paragraph("Aparece una sola vez en la tabla principal. Sus criterios, incidentes y observaciones se muestran únicamente cuando fueron registrados. Se registra cualitativamente como desempeño personal y ciudadano.", panel_small),
                Spacer(1, 10),
            ])
            def two_panels(left, right):
                table = Table([[left, right]], colWidths=[available_width / 2 - 8, available_width / 2 - 8], rowHeights=[page_size[1] - 72])
                table.setStyle(TableStyle([
                    ("BACKGROUND", (0, 0), (-1, -1), "#fbfcfe"),
                    ("BOX", (0, 0), (-1, -1), 1.2, "#17365d"), ("INNERGRID", (0, 0), (-1, -1), .5, "#c4ced9"),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 12),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 12), ("TOPPADDING", (0, 0), (-1, -1), 10),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
                ]))
                return table
            seal_width = available_width / 2 - 32
            seal_table = Table(
                [[""], [Paragraph("SELLO DEL CENTRO EDUCATIVO", panel_center_title)]],
                colWidths=[seal_width],
                rowHeights=[90, 24],
            )
            seal_table.setStyle(TableStyle([
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
                ("LINEBELOW", (0, 0), (0, 0), .8, "#26384a"),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]))
            seal_table.hAlign = "CENTER"
            right_panel = notes + panel([seal_table])
            story += [two_panels(cover, identity), PageBreak(), two_panels(academic + conduct_panel, right_panel)]
        else:
            story += [Paragraph("Resumen de notas por materia y cortes evaluativos", styles["Heading3"]), summary_table, Spacer(1, 6)]
            if include_conduct and conduct_fields and has_conduct_details:
                story += [Paragraph("La conducta se registra como desempeño personal y ciudadano, de forma cualitativa.", styles["Normal"]), Spacer(1, 8), Paragraph("Detalle de conducta", styles["Heading3"]), conduct_table, Spacer(1, 10)]
            if len(extraordinary) > 1:
                story += [Paragraph("Notas extraordinarias registradas", styles["Heading3"]), extraordinary_table, Spacer(1, 10)]
            story += [Paragraph(f"Promedio de los parciales seleccionados: {average_text}", styles["Normal"]), Paragraph(f"Criterios evaluativos: {current['evaluation_criteria'] or 'No registrados'}", styles["Normal"]), Spacer(1, 6), Paragraph("Reglas de evaluación", styles["Heading3"]), Paragraph(rules, styles["Normal"]), Spacer(1, 28), Paragraph("______________________________                         ______________________________", center_style), Paragraph("Firma del docente                                                        Firma del estudiante/tutor", center_style)]
    def booklet_page(canvas, doc):
        draw_standard_pdf_header(canvas, doc, fallback_settings.get("school_name") or "Centro educativo", fallback_settings.get("academic_year") or datetime.now().year)
        if not final_format:
            return
        canvas.saveState()
        # Maquetación institucional para impresión horizontal y doblado al centro.
        # La línea central queda fuera del contenido y sirve como guía de pliegue.
        canvas.setStrokeColorRGB(.55, .61, .70)
        canvas.setDash(3, 3)
        canvas.line(page_size[0] / 2, 18, page_size[0] / 2, page_size[1] - 18)
        canvas.setDash()
        canvas.setStrokeColorRGB(.08, .21, .38)
        canvas.setLineWidth(2)
        canvas.line(document.leftMargin, page_size[1] - 20, page_size[0] - document.rightMargin, page_size[1] - 20)
        canvas.restoreState()
    if final_format:
        document.build(story, onFirstPage=booklet_page, onLaterPages=booklet_page)
    else:
        document.build(story, onFirstPage=booklet_page, onLaterPages=booklet_page)
    output.seek(0)
    if len(students) == 1:
        student = students[0]
        grade = student["group_grade"] or student["group_name"] or "sin-grado"
        suffix = "-a4-plegable" if final_format else ""
        filename = secure_filename(f"boletin-{student['name']}-{grade}{suffix}.pdf")
    elif final_format:
        filename = "boletin-final-a4-plegable-varios-estudiantes.pdf"
    else:
        filename = "reportes-academicos.pdf"
    return send_file(output, mimetype="application/pdf", as_attachment=True, download_name=filename)


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
