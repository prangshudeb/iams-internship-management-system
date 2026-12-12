"""MySQL helper: connection, auto-creation of database/tables, small query helpers."""
import os
from contextlib import contextmanager

import mysql.connector


def _config(with_db=True):
    cfg = {
        "host": os.getenv("DB_HOST", "localhost"),
        "port": int(os.getenv("DB_PORT", "3306")),
        "user": os.getenv("DB_USER", "root"),
        "password": os.getenv("DB_PASSWORD", ""),
        "charset": "utf8mb4",
    }
    if with_db:
        cfg["database"] = os.getenv("DB_NAME", "dit_attendance")
    return cfg


SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
        id INT AUTO_INCREMENT PRIMARY KEY,
        role VARCHAR(12) NOT NULL,
        name VARCHAR(120) NOT NULL,
        email VARCHAR(150) NOT NULL,
        phone VARCHAR(15) NOT NULL,
        username VARCHAR(40) NOT NULL UNIQUE,
        password_hash VARCHAR(255) NOT NULL,
        is_active TINYINT(1) NOT NULL DEFAULT 1,
        must_change_password TINYINT(1) NOT NULL DEFAULT 0,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        last_login DATETIME NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS batches (
        id INT AUTO_INCREMENT PRIMARY KEY,
        coordinator_id INT NULL,
        name VARCHAR(150) NOT NULL,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY uq_coord_name (coordinator_id, name),
        FOREIGN KEY (coordinator_id) REFERENCES users(id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS interns (
        id INT AUTO_INCREMENT PRIMARY KEY,
        batch_id INT NOT NULL,
        email VARCHAR(150),
        name VARCHAR(150) NOT NULL,
        father_name VARCHAR(150),
        phone VARCHAR(15) NOT NULL,
        roll_no VARCHAR(60) NOT NULL,
        college_name VARCHAR(200),
        university_name VARCHAR(200),
        course VARCHAR(100),
        branch VARCHAR(100),
        year_of_study VARCHAR(20),
        semester VARCHAR(20),
        report_submitted TINYINT(1) NOT NULL DEFAULT 0,
        mini_project_marks DECIMAL(5,2) NULL,
        final_marks DECIMAL(5,2) NULL,
        UNIQUE KEY uq_batch_roll (batch_id, roll_no),
        FOREIGN KEY (batch_id) REFERENCES batches(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS internship_days (
        id INT AUTO_INCREMENT PRIMARY KEY,
        batch_id INT NOT NULL,
        day_date DATE NOT NULL,
        UNIQUE KEY uq_batch_date (batch_id, day_date),
        FOREIGN KEY (batch_id) REFERENCES batches(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS qr_sessions (
        id INT AUTO_INCREMENT PRIMARY KEY,
        day_id INT NOT NULL,
        token VARCHAR(64) NOT NULL UNIQUE,
        created_at DATETIME NOT NULL,
        expires_at DATETIME NOT NULL,
        is_active TINYINT(1) NOT NULL DEFAULT 1,
        FOREIGN KEY (day_id) REFERENCES internship_days(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS attendance (
        id INT AUTO_INCREMENT PRIMARY KEY,
        intern_id INT NOT NULL,
        day_id INT NOT NULL,
        marked_at DATETIME NOT NULL,
        method VARCHAR(10) NOT NULL DEFAULT 'QR',
        ip_address VARCHAR(45),
        user_agent VARCHAR(255),
        UNIQUE KEY uq_intern_day (intern_id, day_id),
        FOREIGN KEY (intern_id) REFERENCES interns(id) ON DELETE CASCADE,
        FOREIGN KEY (day_id) REFERENCES internship_days(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS assessment_meta (
        batch_id INT PRIMARY KEY,
        questions LONGTEXT NOT NULL,
        answer_key LONGTEXT NULL,
        topics LONGTEXT NULL,
        max_score DECIMAL(6,2) NULL,
        filename VARCHAR(200),
        uploaded_at DATETIME,
        FOREIGN KEY (batch_id) REFERENCES batches(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS assessments (
        id INT AUTO_INCREMENT PRIMARY KEY,
        batch_id INT NOT NULL,
        intern_id INT NOT NULL,
        submitted_at DATETIME NULL,
        email VARCHAR(150),
        score DECIMAL(6,2) NULL,
        max_score DECIMAL(6,2) NULL,
        report_link TEXT NULL,
        answers LONGTEXT NULL,
        UNIQUE KEY uq_assess (batch_id, intern_id),
        FOREIGN KEY (batch_id) REFERENCES batches(id) ON DELETE CASCADE,
        FOREIGN KEY (intern_id) REFERENCES interns(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS audit_log (
        id INT AUTO_INCREMENT PRIMARY KEY,
        at DATETIME NOT NULL,
        user_id INT NULL,
        user_name VARCHAR(120),
        action VARCHAR(40) NOT NULL,
        batch_id INT NULL,
        batch_name VARCHAR(150),
        note TEXT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
]


def init_db():
    """Create the database (if missing) and all tables."""
    name = os.getenv("DB_NAME", "dit_attendance")
    conn = mysql.connector.connect(**_config(with_db=False))
    cur = conn.cursor()
    cur.execute(f"CREATE DATABASE IF NOT EXISTS `{name}` CHARACTER SET utf8mb4")
    conn.commit()
    cur.close()
    conn.close()
    with get_conn() as c:
        cur = c.cursor()
        for stmt in SCHEMA:
            cur.execute(stmt)
        _migrate(cur)
        cur.close()


NEW_COLUMNS = [
    ("batches", "is_archive", "TINYINT(1) NOT NULL DEFAULT 0"),
    ("batches", "lock_status", "VARCHAR(12) NOT NULL DEFAULT 'open'"),
    ("batches", "lock_requested_at", "DATETIME NULL"),
    ("batches", "lock_requested_by", "INT NULL"),
    ("batches", "lock_note", "TEXT NULL"),
    ("batches", "certs_distributed_on", "DATE NULL"),
    ("batches", "locked_at", "DATETIME NULL"),
    ("batches", "locked_by", "INT NULL"),
    ("batches", "review_note", "TEXT NULL"),
    ("interns", "title", "VARCHAR(20) NULL"),
    ("interns", "sex", "VARCHAR(20) NULL"),
    ("interns", "preferred_project", "VARCHAR(255) NULL"),
    ("interns", "registered_at", "VARCHAR(60) NULL"),
    ("interns", "declaration", "VARCHAR(255) NULL"),
    ("interns", "assess_status", "VARCHAR(12) NULL"),        # NULL = appeared, 'absent', 'rescheduled'
    ("interns", "reschedule_date", "DATE NULL"),
    ("interns", "status_note", "VARCHAR(255) NULL"),
    ("batches", "assessment_over_at", "DATETIME NULL"),
    ("interns", "cert_exception", "VARCHAR(10) NULL"),      # NULL | requested | allowed | denied  (Authority decides)
    ("interns", "cert_reason", "VARCHAR(500) NULL"),        # coordinator's reason for the request
    ("interns", "cert_decision", "VARCHAR(500) NULL"),      # Authority's note
    ("interns", "cert_decided_at", "DATETIME NULL"),
    ("interns", "cert_decided_by", "INT NULL"),
]


def _has_column(cur, table, column):
    cur.execute("SELECT COUNT(*) FROM information_schema.columns WHERE table_schema=DATABASE() "
                "AND table_name=%s AND column_name=%s", (table, column))
    return cur.fetchone()[0] > 0


def _migrate(cur):
    """Upgrade a database made by the earlier (single-coordinator) version."""
    if not _has_column(cur, "batches", "coordinator_id"):
        cur.execute("ALTER TABLE batches ADD COLUMN coordinator_id INT NULL AFTER id")
        try:
            cur.execute("ALTER TABLE batches DROP INDEX name")
        except Exception:
            pass
        cur.execute("ALTER TABLE batches ADD UNIQUE KEY uq_coord_name (coordinator_id, name)")
        cur.execute("ALTER TABLE batches ADD CONSTRAINT fk_batch_coord "
                    "FOREIGN KEY (coordinator_id) REFERENCES users(id)")
    # the top account is now simply called "Admin"
    cur.execute("UPDATE users SET name='Authority' WHERE role='superadmin' AND name IN ('Admin','Super Admin')")
    for table, col, ddl in NEW_COLUMNS:      # lock workflow + extra registration fields
        if not _has_column(cur, table, col):
            cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    # students studying directly under a University: College / Institute = University
    cur.execute("UPDATE interns SET college_name=university_name "
                "WHERE (college_name IS NULL OR college_name='') AND university_name IS NOT NULL AND university_name<>''")


@contextmanager
def get_conn():
    conn = mysql.connector.connect(**_config())
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def query(sql, params=(), one=False):
    with get_conn() as c:
        cur = c.cursor(dictionary=True)
        cur.execute(sql, params)
        rows = cur.fetchall()
        cur.close()
    return (rows[0] if rows else None) if one else rows


def execute(sql, params=()):
    with get_conn() as c:
        cur = c.cursor()
        cur.execute(sql, params)
        last_id, count = cur.lastrowid, cur.rowcount
        cur.close()
    return last_id, count


def executemany(sql, seq):
    with get_conn() as c:
        cur = c.cursor()
        cur.executemany(sql, seq)
        cur.close()
