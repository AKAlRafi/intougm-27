"""Authentication, ticket ordering, QRIS notifications, and email delivery."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import smtplib
import sqlite3
import string
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests
from qris_emv import QRISError, build_dynamic_payload, qr_data_uri, validate_static_payload
from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from flask import Blueprint, current_app, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

store = Blueprint("store", __name__)
PACKAGES = {
    "Single": {"size": 1, "price": 50000},
    "Duo": {"size": 2, "price": 80000},
    "Trio": {"size": 3, "price": 145000},
    "Circle": {"size": 5, "price": 225000},
}
LEGACY_PACKAGE_ALIASES = {
    # Keep older links and saved client requests working after the label cleanup.
    "Dewekan": "Single",
    "Child-Free/Duo": "Duo",
    "Keluarga Berencana/Trio": "Trio",
    "Betigo": "Trio",
    "Keluarga Besar/Circle": "Circle",
    "Belimo": "Circle",
}
PACKAGE_PHASES = ("Early Bird", "Presale", "Normal", "Flashsale", "Sosialisasi")
TICKET_NOT_FOR_SALE = "Belum Dijual"
PHASE_DEFAULT_PRICES = {
    "Early Bird": {"Single": 38000, "Duo": 0, "Trio": 108000, "Circle": 0},
    "Presale": {"Single": 45000, "Duo": 80000, "Trio": 0, "Circle": 0},
    "Normal": {"Single": 50000, "Duo": 0, "Trio": 145000, "Circle": 225000},
    # The fixed price sheet marks Flashsale prices as adaptive; admin must set them.
    "Flashsale": {"Single": 0, "Duo": 0, "Trio": 0, "Circle": 0},
    "Sosialisasi": {"Single": 38000, "Duo": 0, "Trio": 105000, "Circle": 0},
}
REFERRAL_DEFAULT_PRICES = {
    "school": {
        "Early Bird": {"Single": 36000, "Duo": 0, "Trio": 105000, "Circle": 0},
        "Presale": {"Single": 40000, "Duo": 75000, "Trio": 0, "Circle": 0},
        "Normal": {"Single": 45000, "Duo": 0, "Trio": 130000, "Circle": 205000},
        "Flashsale": {"Single": 0, "Duo": 0, "Trio": 0, "Circle": 0},
        "Sosialisasi": {"Single": 38000, "Duo": 0, "Trio": 105000, "Circle": 0},
    },
    "ba": {
        "Early Bird": {"Single": 0, "Duo": 0, "Trio": 0, "Circle": 0},
        "Presale": {"Single": 40000, "Duo": 75000, "Trio": 0, "Circle": 0},
        "Normal": {"Single": 45000, "Duo": 0, "Trio": 130000, "Circle": 205000},
        "Flashsale": {"Single": 0, "Duo": 0, "Trio": 0, "Circle": 0},
        "Sosialisasi": {"Single": 0, "Duo": 0, "Trio": 0, "Circle": 0},
    },
}
JAKARTA = ZoneInfo("Asia/Jakarta")
TICKET_ALPHABET = string.ascii_uppercase + string.digits
EMAIL_RE = re.compile(
    r"^[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?"
    r"(?:\.[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?)+$",
    re.IGNORECASE,
)
PHONE_RE = re.compile(r"^\+?[0-9][0-9 ().-]{7,22}$")
_PASSWORD_HASHER = PasswordHasher(type=Type.ID, time_cost=3, memory_cost=65536, parallelism=2)
_DUMMY_PASSWORD_HASH = _PASSWORD_HASHER.hash("not-a-real-user-password")
PENDING_REGISTRATION_TTL = timedelta(minutes=20)
PENDING_REGISTRATION_TTL_MINUTES = int(PENDING_REGISTRATION_TTL.total_seconds() // 60)


def _hash_password(password):
    """Create a salted Argon2id password hash for a newly registered user."""
    return _PASSWORD_HASHER.hash(password)


def _verify_password(encoded_hash, password):
    """Verify Argon2id hashes and transparently upgrade older Werkzeug hashes."""
    if encoded_hash.startswith("$argon2id$"):
        try:
            valid = _PASSWORD_HASHER.verify(encoded_hash, password)
            return valid, _PASSWORD_HASHER.check_needs_rehash(encoded_hash)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False, False

    # Compatibility for accounts created before the Argon2id migration.
    try:
        valid = check_password_hash(encoded_hash, password)
    except (ValueError, TypeError):
        return False, False
    return valid, valid


@contextmanager
def _sqlite_connection(path):
    # Startup may overlap with another app process or a SQLite GUI editor.
    # Wait for a short-lived writer instead of failing immediately.
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


@contextmanager
def _db():
    conn = sqlite3.connect(current_app.config["INTO_DATABASE"])
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _json_object():
    payload = request.get_json(silent=True)
    return payload if isinstance(payload, dict) else {}


def _valid_email(value):
    if not isinstance(value, str) or len(value) > 254 or not EMAIL_RE.fullmatch(value):
        return False
    local, domain = value.rsplit("@", 1)
    return (
        len(local) <= 64
        and not local.startswith(".")
        and not local.endswith(".")
        and ".." not in local
        and all(len(label) <= 63 for label in domain.split("."))
    )


def _valid_phone(value):
    return bool(PHONE_RE.fullmatch(value))


def _valid_whatsapp_group(value):
    try:
        parsed = urlsplit(value.strip())
        return (
            parsed.scheme == "https"
            and parsed.hostname == "chat.whatsapp.com"
            and len(parsed.path.strip("/")) >= 8
            and "replace-with" not in parsed.path.lower()
        )
    except (AttributeError, ValueError):
        return False


def init_store(app):
    Path(app.config["INTO_DATABASE"]).parent.mkdir(parents=True, exist_ok=True)
    with _sqlite_connection(app.config["INTO_DATABASE"]) as db:
        db.executescript("""
        PRAGMA foreign_keys = ON;
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY, full_name TEXT NOT NULL, school TEXT NOT NULL,
          phone TEXT NOT NULL, email TEXT NOT NULL UNIQUE COLLATE NOCASE,
          password_hash TEXT NOT NULL, is_verified INTEGER NOT NULL DEFAULT 0,
          role TEXT NOT NULL DEFAULT 'user', referral_code TEXT UNIQUE COLLATE NOCASE,
          verify_token_hash TEXT, verify_expires_at TEXT, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pending_users (
          id INTEGER PRIMARY KEY, full_name TEXT NOT NULL, school TEXT NOT NULL,
          phone TEXT NOT NULL, email TEXT NOT NULL UNIQUE COLLATE NOCASE,
          password_hash TEXT NOT NULL, verify_token_hash TEXT UNIQUE,
          expires_at TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS vouchers (
          code TEXT PRIMARY KEY COLLATE NOCASE, discount_amount INTEGER NOT NULL,
          expires_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
          referral_type TEXT NOT NULL DEFAULT 'other',
          usage_limit INTEGER
        );
        CREATE TABLE IF NOT EXISTS ticket_pricing_settings (
          id INTEGER PRIMARY KEY CHECK(id=1), mode TEXT NOT NULL DEFAULT 'manual',
          manual_phase TEXT NOT NULL DEFAULT 'Belum Dijual'
        );
        CREATE TABLE IF NOT EXISTS ticket_phase_prices (
          phase TEXT NOT NULL, package TEXT NOT NULL, price INTEGER NOT NULL,
          starts_at TEXT, ends_at TEXT, PRIMARY KEY(phase,package)
        );
        CREATE TABLE IF NOT EXISTS ticket_phase_referral_prices (
          referral_type TEXT NOT NULL CHECK(referral_type IN ('school','ba')),
          phase TEXT NOT NULL, package TEXT NOT NULL, price INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY(referral_type,phase,package)
        );
        CREATE TABLE IF NOT EXISTS voucher_discount_settings (
          referral_type TEXT NOT NULL CHECK(referral_type IN ('school','ba')),
          package TEXT NOT NULL,
          discount_amount INTEGER CHECK(discount_amount IS NULL OR discount_amount >= 0),
          PRIMARY KEY(referral_type, package)
        );
        CREATE TABLE IF NOT EXISTS orders (
          id TEXT PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
          package TEXT NOT NULL, amount INTEGER NOT NULL, discount_amount INTEGER NOT NULL DEFAULT 0,
          voucher_code TEXT, status TEXT NOT NULL DEFAULT 'PENDING',
          midtrans_token TEXT, midtrans_redirect_url TEXT,
          created_at TEXT NOT NULL, paid_at TEXT, email_sent_at TEXT,
          sheets_synced_at TEXT, sheets_claimed_at TEXT,
          qris_amount INTEGER, qris_expires_at TEXT
        );
        CREATE TABLE IF NOT EXISTS qris_notification_events (
          id INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE,
          amount INTEGER NOT NULL, received_at TEXT NOT NULL,
          status TEXT NOT NULL CHECK(status IN ('MATCHED','UNMATCHED')),
          order_id TEXT REFERENCES orders(id),
          reason TEXT
        );
        CREATE TABLE IF NOT EXISTS ba_missions (
          mission_key TEXT PRIMARY KEY, stage TEXT NOT NULL, title TEXT NOT NULL,
          sort_order INTEGER NOT NULL, description TEXT NOT NULL DEFAULT '',
          starts_at TEXT, ends_at TEXT, resource_url TEXT NOT NULL DEFAULT '',
          link_required INTEGER NOT NULL DEFAULT 0, is_active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS ba_stage_settings (
          stage TEXT PRIMARY KEY, start_at TEXT NOT NULL, end_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS school_referrals (
          id INTEGER PRIMARY KEY, school TEXT NOT NULL UNIQUE COLLATE NOCASE,
          referral_code TEXT UNIQUE COLLATE NOCASE,
          active INTEGER NOT NULL DEFAULT 0 CHECK(active IN (0,1)),
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS school_referral_prices (
          id INTEGER PRIMARY KEY,
          school TEXT NOT NULL COLLATE NOCASE REFERENCES school_referrals(school) ON UPDATE CASCADE ON DELETE CASCADE,
          phase TEXT NOT NULL,
          package TEXT NOT NULL,
          price INTEGER NOT NULL CHECK(price >= 0),
          active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
          UNIQUE(school,phase,package)
        );
        CREATE TABLE IF NOT EXISTS ba_referral_codes (
          code TEXT PRIMARY KEY COLLATE NOCASE,
          ba_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          active INTEGER NOT NULL DEFAULT 1,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS app_migrations (
          name TEXT PRIMARY KEY, applied_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ba_mission_submissions (
          id INTEGER PRIMARY KEY, ba_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          mission_key TEXT NOT NULL REFERENCES ba_missions(mission_key),
          file_name TEXT NOT NULL, mime_type TEXT NOT NULL, evidence BLOB NOT NULL,
          status TEXT NOT NULL DEFAULT 'PENDING', submitted_at TEXT NOT NULL,
          reviewed_by INTEGER REFERENCES users(id), reviewed_at TEXT, review_note TEXT,
          UNIQUE(ba_user_id, mission_key)
        );
        CREATE TABLE IF NOT EXISTS order_participants (
          id INTEGER PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
          full_name TEXT NOT NULL, school TEXT NOT NULL, email TEXT NOT NULL,
          phone TEXT NOT NULL, ticket_code TEXT UNIQUE, email_sent_at TEXT,
          email_claimed_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_order_participants_order ON order_participants(order_id);
        CREATE INDEX IF NOT EXISTS idx_ba_submissions_status ON ba_mission_submissions(status, submitted_at DESC);
        CREATE INDEX IF NOT EXISTS idx_ba_submissions_user ON ba_mission_submissions(ba_user_id, mission_key);
        CREATE INDEX IF NOT EXISTS idx_ba_referral_codes_user ON ba_referral_codes(ba_user_id, active);
        CREATE INDEX IF NOT EXISTS idx_pending_users_expiry ON pending_users(expires_at);
        """)
        school_price_columns = {row[1] for row in db.execute("PRAGMA table_info(school_referral_prices)")}
        if "active" not in school_price_columns:
            db.execute("ALTER TABLE school_referral_prices ADD COLUMN active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1))")
        for stage_setting in (
            ("Stage 1", "2026-12-15T00:00:00+07:00", "2026-12-30T23:59:59+07:00"),
            ("Stage 2", "2027-01-01T00:00:00+07:00", "2027-01-09T23:59:59+07:00"),
            ("Stage 3", "2027-01-10T00:00:00+07:00", "2027-01-21T23:59:59+07:00"),
        ):
            db.execute("INSERT OR IGNORE INTO ba_stage_settings(stage,start_at,end_at) VALUES(?,?,?)",
                       stage_setting)
        school_list_path = Path(__file__).resolve().parent / "data" / "sekolah_sumsel.txt"
        if school_list_path.is_file():
            school_created_at = datetime.now(timezone.utc).isoformat()
            db.executemany(
                "INSERT OR IGNORE INTO school_referrals(school,active,created_at) VALUES(?,0,?)",
                [(name.strip(), school_created_at) for name in
                 school_list_path.read_text(encoding="utf-8").splitlines() if name.strip()],
            )
        school_created_at = datetime.now(timezone.utc).isoformat()
        for source_table in ("users", "pending_users", "order_participants"):
            db.execute(
                f"INSERT OR IGNORE INTO school_referrals(school,active,created_at) "
                f"SELECT DISTINCT TRIM(school),0,? FROM {source_table} "
                "WHERE school IS NOT NULL AND TRIM(school)<>''",
                (school_created_at,),
            )
        canonical_school = "SMA Ignatius Global School Palembang"
        matching_schools = db.execute(
            "SELECT id,school,referral_code,active FROM school_referrals "
            "WHERE school LIKE '%Ignatius Global School%' COLLATE NOCASE"
        ).fetchall()
        canonical_row = next(
            (row for row in matching_schools if row["school"].casefold() == canonical_school.casefold()),
            None,
        )
        if not canonical_row:
            db.execute(
                "INSERT OR IGNORE INTO school_referrals(school,active,created_at) VALUES(?,0,?)",
                (canonical_school, school_created_at),
            )
            canonical_row = db.execute(
                "SELECT id,school,referral_code,active FROM school_referrals WHERE school=? COLLATE NOCASE",
                (canonical_school,),
            ).fetchone()
        for alias in matching_schools:
            if alias["id"] == canonical_row["id"]:
                continue
            for source_table in ("users", "pending_users", "order_participants"):
                db.execute(f"UPDATE {source_table} SET school=? WHERE school=? COLLATE NOCASE",
                           (canonical_school, alias["school"]))
            for custom_price in db.execute(
                "SELECT phase,package,price,active FROM school_referral_prices WHERE school=? COLLATE NOCASE",
                (alias["school"],),
            ).fetchall():
                db.execute("""INSERT OR IGNORE INTO school_referral_prices(school,phase,package,price,active)
                    VALUES(?,?,?,?,?)""",
                    (canonical_school, custom_price["phase"], custom_price["package"],
                     custom_price["price"], custom_price["active"]))
            db.execute("DELETE FROM school_referral_prices WHERE school=? COLLATE NOCASE", (alias["school"],))
            if alias["referral_code"] and not canonical_row["referral_code"]:
                db.execute("UPDATE school_referrals SET referral_code=?,active=? WHERE id=?",
                           (alias["referral_code"], alias["active"], canonical_row["id"]))
                canonical_row = db.execute(
                    "SELECT id,school,referral_code,active FROM school_referrals WHERE id=?",
                    (canonical_row["id"],),
                ).fetchone()
            db.execute("DELETE FROM school_referrals WHERE id=?", (alias["id"],))
        db.execute("INSERT OR IGNORE INTO ticket_pricing_settings(id,mode,manual_phase) VALUES(1,'manual','Belum Dijual')")
        for phase in PACKAGE_PHASES:
            for package_name, package in PACKAGES.items():
                db.execute("""INSERT OR IGNORE INTO ticket_phase_prices(phase,package,price)
                    VALUES(?,?,?)""", (phase, package_name, PHASE_DEFAULT_PRICES[phase][package_name]))
                for referral_type in ("school", "ba"):
                    db.execute("""INSERT OR IGNORE INTO ticket_phase_referral_prices
                        (referral_type,phase,package,price) VALUES(?,?,?,?)""",
                        (referral_type, phase, package_name,
                         REFERRAL_DEFAULT_PRICES[referral_type][phase][package_name]))
        for referral_type in ("school", "ba"):
            for package_name in PACKAGES:
                db.execute("""INSERT OR IGNORE INTO voucher_discount_settings
                    (referral_type,package,discount_amount) VALUES(?,?,NULL)""",
                    (referral_type, package_name))
        sales_hold_migration = db.execute(
            "SELECT 1 FROM app_migrations WHERE name='default_ticket_sales_hold_v1'"
        ).fetchone()
        if not sales_hold_migration:
            current_pricing = db.execute(
                "SELECT mode FROM ticket_pricing_settings WHERE id=1"
            ).fetchone()
            if current_pricing and current_pricing["mode"] == "manual":
                db.execute(
                    "UPDATE ticket_pricing_settings SET manual_phase=? WHERE id=1",
                    (TICKET_NOT_FOR_SALE,),
                )
            db.execute("INSERT INTO app_migrations(name,applied_at) VALUES(?,?)",
                       ("default_ticket_sales_hold_v1", datetime.now(timezone.utc).isoformat()))
        package_label_migration = db.execute(
            "SELECT 1 FROM app_migrations WHERE name='normalize_package_labels_v1'"
        ).fetchone()
        if not package_label_migration:
            # Move saved configuration and historical order labels to the new names.
            for old_name, new_name in LEGACY_PACKAGE_ALIASES.items():
                if old_name in PACKAGES:
                    continue
                db.execute("""INSERT OR REPLACE INTO ticket_phase_prices
                    (phase,package,price,starts_at,ends_at)
                    SELECT phase,?,price,starts_at,ends_at FROM ticket_phase_prices WHERE package=?""",
                    (new_name, old_name))
                db.execute("""INSERT OR REPLACE INTO ticket_phase_referral_prices
                    (referral_type,phase,package,price)
                    SELECT referral_type,phase,?,price FROM ticket_phase_referral_prices WHERE package=?""",
                    (new_name, old_name))
                db.execute("""INSERT OR REPLACE INTO voucher_discount_settings
                    (referral_type,package,discount_amount)
                    SELECT referral_type,?,discount_amount FROM voucher_discount_settings WHERE package=?""",
                    (new_name, old_name))
                db.execute("""INSERT OR IGNORE INTO school_referral_prices
                    (school,phase,package,price,active)
                    SELECT school,phase,?,price,active FROM school_referral_prices WHERE package=?""",
                    (new_name, old_name))
                db.execute("DELETE FROM ticket_phase_prices WHERE package=?", (old_name,))
                db.execute("DELETE FROM ticket_phase_referral_prices WHERE package=?", (old_name,))
                db.execute("DELETE FROM voucher_discount_settings WHERE package=?", (old_name,))
                db.execute("DELETE FROM school_referral_prices WHERE package=?", (old_name,))
                db.execute("UPDATE orders SET package=? WHERE package=?", (new_name, old_name))
            db.execute("INSERT INTO app_migrations(name,applied_at) VALUES(?,?)",
                       ("normalize_package_labels_v1", datetime.now(timezone.utc).isoformat()))
        participant_columns = {row[1] for row in db.execute("PRAGMA table_info(order_participants)")}
        if "email_sent_at" not in participant_columns:
            db.execute("ALTER TABLE order_participants ADD COLUMN email_sent_at TEXT")
        if "email_claimed_at" not in participant_columns:
            db.execute("ALTER TABLE order_participants ADD COLUMN email_claimed_at TEXT")
        voucher_columns = {row[1] for row in db.execute("PRAGMA table_info(vouchers)")}
        if "usage_limit" not in voucher_columns:
            db.execute("ALTER TABLE vouchers ADD COLUMN usage_limit INTEGER")
        user_columns = {row[1] for row in db.execute("PRAGMA table_info(users)")}
        if "role" not in user_columns:
            db.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user'")
        if "referral_code" not in user_columns:
            db.execute("ALTER TABLE users ADD COLUMN referral_code TEXT")
        if "referral_type" not in voucher_columns:
            db.execute("ALTER TABLE vouchers ADD COLUMN referral_type TEXT NOT NULL DEFAULT 'other'")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_referral_code ON users(referral_code) WHERE referral_code IS NOT NULL")
        legacy_code_migration = db.execute(
            "SELECT 1 FROM app_migrations WHERE name='ba_self_created_codes_v1'"
        ).fetchone()
        if not legacy_code_migration:
            # Preserve generated referral codes for historical order attribution, but let
            # each existing BA choose their own active code once under the new flow.
            old_codes = db.execute(
                "SELECT id,referral_code FROM users WHERE role='ba' AND referral_code IS NOT NULL"
            ).fetchall()
            migration_time = datetime.now(timezone.utc).isoformat()
            for old_code in old_codes:
                db.execute("""INSERT OR IGNORE INTO ba_referral_codes(code,ba_user_id,active,created_at)
                    VALUES(?,?,0,?)""", (old_code["referral_code"], old_code["id"], migration_time))
                db.execute("UPDATE users SET referral_code=NULL WHERE id=?", (old_code["id"],))
            db.execute("INSERT INTO app_migrations(name,applied_at) VALUES('ba_self_created_codes_v1',?)",
                       (migration_time,))
        missions = [
            ("stage-1-quest-1", "Stage 1", "Ajak teman mendaftar dengan kode BA",
             "Ajak 5 teman berbeda dari sekolah yang sama untuk mendaftar paket InTO menggunakan kode khusus Brand Ambassador dan menyelesaikan pembayaran. Sistem menghitung pembayaran secara otomatis; bukti tidak perlu diunggah.", 1,
             "2026-12-15T00:00:00+07:00", "2026-12-30T23:59:59+07:00", "", 0),
            ("stage-1-quest-2", "Stage 1", "Sebarkan poster dan konten Early Bird",
             "Sebarkan poster Early Bird, konten/Reels, dan broadcast. Ikuti Instagram @ikagamass_ugm dan TikTok @intougm. Gunakan akun utama yang terbuka dan memiliki foto profil. Sertakan #InTOUGM2027 #EkspedisiKiranaBoreal #AyoDaftarInTO #TryoutAsik #TryoutUTBK #Tryout #TryoutSMA #TryoutPalembang. Kirim screenshot bukti dari setiap platform minimal 12 jam setelah dibagikan dan sertakan waktu unggah. Materi tersedia di tautan Drive Stage 1.", 2,
             "2026-12-15T00:00:00+07:00", "2026-12-30T23:59:59+07:00", "https://bit.ly/Stage1BrandAmbassadorInTOUGM2027", 0),
            ("stage-1-quest-3", "Stage 1", "Buat video promosi Early Bird",
             "Buat video maksimal 90 detik. Ikuti Instagram @ikagamass_ugm dan TikTok @intougm, mention akun Instagram dan/atau TikTok tersebut, gunakan akun utama yang terbuka, dan hindari konten SARA, provokatif, pornografi, politik, atau menyesatkan. Minta persetujuan penanggung jawab Stage 1 sebelum publikasi. Cantumkan hashtag #InTOUGM2027 #EkspedisiKiranaBoreal #AyoDaftarInTO #TryoutAsik #TryoutUTBK #Tryout #TryoutSMA #TryoutPalembang. Sertakan tautan video dan screenshot dari semua platform; screenshot minimal 12 jam setelah unggah dan menunjukkan waktunya. Materi tersedia di Drive Stage 1.", 3,
             "2026-12-15T00:00:00+07:00", "2026-12-30T23:59:59+07:00", "https://bit.ly/Stage1BrandAmbassadorInTOUGM2027", 1),
            ("stage-2-quest-1", "Stage 2", "Ajak teman mendaftar dengan kode BA",
             "Ajak sebanyak mungkin teman mendaftar paket InTO menggunakan kode khusus Brand Ambassador. Setiap teman yang membayar menambah progres Menuju Tiket Gratis. Penilaian berdasarkan jumlah teman yang diajak, bukan target minimum. Simpan bukti pembelian teman untuk dikumpulkan.", 4,
             "2027-01-01T00:00:00+07:00", "2027-01-09T23:59:59+07:00", "", 0),
            ("stage-2-quest-2", "Stage 2", "Repost dan sebarkan materi Early Bird",
             "Repost Story, Reels, dan Feeds InTO dari @ikagamass_ugm serta sebarkan poster Early Bird. Ikuti Instagram @ikagamass_ugm dan TikTok @intougm; gunakan akun utama yang terbuka. Tambahkan hashtag #InTOUGM2027 #EkspedisiKiranaBoreal #AyoDaftarInTO #TryoutAsik #TryoutUTBK #Tryout #TryoutSMA #TryoutPalembang. Sebarkan konten di Instagram, TikTok, Twitter, atau platform lain. Kirim screenshot semua unggahan minimal 10 jam setelah publikasi dengan bukti waktunya. Materi tersedia di Drive Stage 2.", 5,
             "2027-01-01T00:00:00+07:00", "2027-01-09T23:59:59+07:00", "https://bit.ly/Stage2BrandAmbassadorInTOUGM2027", 0),
            ("stage-2-quest-3", "Stage 2", "Promosikan fase Presale",
             "Sebarkan poster Presale, konten/Reels, dan broadcast. Ikuti Instagram @ikagamass_ugm dan TikTok @intougm; gunakan akun utama yang terbuka. Tambahkan hashtag #InTOUGM2027 #JelajahRimbaAsaMenggapaiPelitaCita #AyoDaftarInTO #TryoutAsik #TryoutUTBK #Tryout #TryoutSMA #TryoutPalembang. Broadcast ke minimal 3 grup LINE/WhatsApp yang masing-masing beranggotakan minimal 5 siswa SMA kelas 11/12; tambahan grup hingga maksimal 10 dapat menambah poin. Kirim screenshot semua bukti minimal 10 jam setelah dibagikan dengan waktu unggah. Materi tersedia di Drive Stage 2.", 6,
             "2027-01-01T00:00:00+07:00", "2027-01-09T23:59:59+07:00", "https://bit.ly/Stage2BrandAmbassadorInTOUGM2027", 0),
            ("stage-3-quest-1", "Stage 3", "Ajak teman mendaftar dengan kode BA",
             "Ajak sebanyak mungkin teman mendaftar paket InTO menggunakan kode khusus Brand Ambassador. Setiap teman yang membayar menambah progres Menuju Tiket Gratis. Penilaian berdasarkan jumlah teman yang diajak, bukan target minimum. Simpan bukti pembelian teman untuk dikumpulkan.", 7,
             "2027-01-10T00:00:00+07:00", "2027-01-21T23:59:59+07:00", "", 0),
            ("stage-3-quest-2", "Stage 3", "Sebarkan materi fase Normal",
             "Sebarkan poster, konten, dan broadcast fase Normal. Ikuti Instagram @ikagamass_ugm dan TikTok @intougm; gunakan akun utama yang terbuka. Cantumkan hashtag #InTOUGM2027 #EkspedisiKiranaBoreal #AyoDaftarInTO #TryoutAsik #TryoutUTBK #Tryout #TryoutSMA #TryoutPalembang. Broadcast ke minimal 3 grup LINE/WhatsApp berisi minimal 5 siswa SMA kelas 11/12; hingga 10 grup dapat menambah poin. Kirim screenshot semua bukti minimal 10 jam setelah unggah dengan bukti waktu.", 8,
             "2027-01-10T00:00:00+07:00", "2027-01-21T23:59:59+07:00", "https://bit.ly/Stage3BrandAmbassadorInTOUGM2027", 0),
            ("stage-3-quest-3", "Stage 3", "Buat video promosi fase Normal dan sebarkan ke grup",
             "Buat video promosi tiket fase Normal maksimal 90 detik; mention @ikagamass_ugm dan/atau @intougm, ikuti kedua akun, gunakan akun utama publik, serta hindari konten SARA, provokatif, pornografi, politik, atau menyesatkan. Kolaborasi maksimal 3 orang dengan fokus konten berbeda dan waktu unggah tidak bersamaan. Minta persetujuan penanggung jawab Stage 3 sebelum publikasi. Cantumkan hashtag #InTOUGM2027 #MelitasRimbaAsaMenggapaiPelitaCita #AyoDaftarInTO #TryoutAsik #TryoutUTBK #Tryout #TryoutSMA #TryoutPalembang. Kirim tautan video, screenshot publikasi minimal 12 jam setelah unggah, dan bukti mengirim video ke teman beda kelas/sekolah untuk dibagikan ke grup angkatan/kelas (minimal 3 orang). Sertakan waktu bukti.", 9,
             "2027-01-10T00:00:00+07:00", "2027-01-21T23:59:59+07:00", "https://bit.ly/Stage3BrandAmbassadorInTOUGM2027", 1),
            ("stage-3-quest-4", "Stage 3", "Buat video promosi fase Flash Sale",
             "Buat video promosi fase Flash Sale maksimal 120 detik. Ikuti Instagram @ikagamass_ugm dan TikTok @intougm, mention salah satu/keduanya, gunakan akun utama publik, dan hindari konten SARA, provokatif, pornografi, politik, atau menyesatkan. Kolaborasi maksimal 3 orang, dengan fokus konten berbeda dan waktu unggah tidak bersamaan. Minta persetujuan penanggung jawab Stage 3 sebelum publikasi. Sertakan hashtag #InTOUGM2027 #EkspedisiKiranaBoreal #AyoDaftarInTO #TryoutAsik #TryoutUTBK #Tryout #TryoutSMA #TryoutPalembang, tautan video, screenshot semua platform minimal 12 jam setelah publikasi, dan bukti waktu unggah. Materi tersedia di Drive Stage 3.", 10,
             "2027-01-10T00:00:00+07:00", "2027-01-21T23:59:59+07:00", "https://bit.ly/Stage3BrandAmbassadorInTOUGM2027", 1),
        ]
        mission_columns = {row[1] for row in db.execute("PRAGMA table_info(ba_missions)")}
        for column, declaration in (("description", "TEXT NOT NULL DEFAULT ''"), ("starts_at", "TEXT"),
                                    ("ends_at", "TEXT"), ("resource_url", "TEXT NOT NULL DEFAULT ''"),
                                    ("link_required", "INTEGER NOT NULL DEFAULT 0"),
                                    ("is_active", "INTEGER NOT NULL DEFAULT 1")):
            if column not in mission_columns:
                db.execute(f"ALTER TABLE ba_missions ADD COLUMN {column} {declaration}")
        submission_columns = {row[1] for row in db.execute("PRAGMA table_info(ba_mission_submissions)")}
        if "evidence_link" not in submission_columns:
            db.execute("ALTER TABLE ba_mission_submissions ADD COLUMN evidence_link TEXT NOT NULL DEFAULT ''")
        mission_migration = db.execute(
            "SELECT 1 FROM app_migrations WHERE name='ba_stage_missions_v1'"
        ).fetchone()
        if not mission_migration:
            db.execute("UPDATE ba_missions SET is_active=0")
            for mission in missions:
                db.execute("""INSERT INTO ba_missions
                    (mission_key,stage,title,description,sort_order,starts_at,ends_at,resource_url,link_required,is_active)
                    VALUES(?,?,?,?,?,?,?,?,?,1)
                    ON CONFLICT(mission_key) DO UPDATE SET stage=excluded.stage,title=excluded.title,
                    description=excluded.description,sort_order=excluded.sort_order,starts_at=excluded.starts_at,
                    ends_at=excluded.ends_at,resource_url=excluded.resource_url,link_required=excluded.link_required,
                    is_active=1""", mission)
            db.execute("INSERT INTO app_migrations(name,applied_at) VALUES('ba_stage_missions_v1',?)",
                       (datetime.now(timezone.utc).isoformat(),))
        auto_referral_migration = db.execute(
            "SELECT 1 FROM app_migrations WHERE name='ba_referral_missions_auto_v1'"
        ).fetchone()
        auto_referral_description = (
            "Ajak 5 teman berbeda dari sekolah yang sama untuk mendaftar paket InTO menggunakan kode referral BA-mu. "
            "Sistem otomatis menghitung teman yang memakai kode BA dan menyelesaikan pembayaran selama Stage ini; "
            "bukti tidak perlu diunggah. Target quest adalah 5 pembayaran dari pengguna berbeda pada setiap Stage. "
            "Progres menuju tiket gratis dihitung dari penyelesaian semua quest per Stage."
        )
        if not auto_referral_migration:
            for mission_key in ("stage-1-quest-1", "stage-2-quest-1", "stage-3-quest-1"):
                db.execute(
                    "UPDATE ba_missions SET description=?,link_required=0 WHERE mission_key=?",
                    (auto_referral_description, mission_key),
                )
            db.execute(
                "INSERT INTO app_migrations(name,applied_at) VALUES('ba_referral_missions_auto_v1',?)",
                (datetime.now(timezone.utc).isoformat(),),
            )
        five_referral_target_migration = db.execute(
            "SELECT 1 FROM app_migrations WHERE name='ba_referral_target_five_per_stage_v1'"
        ).fetchone()
        if not five_referral_target_migration:
            for mission_key in ("stage-1-quest-1", "stage-2-quest-1", "stage-3-quest-1"):
                db.execute(
                    "UPDATE ba_missions SET description=? WHERE mission_key=?",
                    (auto_referral_description, mission_key),
                )
            db.execute(
                "INSERT INTO app_migrations(name,applied_at) VALUES('ba_referral_target_five_per_stage_v1',?)",
                (datetime.now(timezone.utc).isoformat(),),
            )
        stage1_open_migration = db.execute(
            "SELECT 1 FROM app_migrations WHERE name='ba_stage1_open_early_v1'"
        ).fetchone()
        if not stage1_open_migration:
            # Open every Stage 1 quest immediately while retaining its existing deadline.
            stage1_start = "2026-12-04T00:00:00+07:00"
            db.execute("UPDATE ba_stage_settings SET start_at=? WHERE stage='Stage 1'", (stage1_start,))
            db.execute("UPDATE ba_missions SET starts_at=? WHERE stage='Stage 1' AND is_active=1",
                       (stage1_start,))
            db.execute("INSERT INTO app_migrations(name,applied_at) VALUES(?,?)",
                       ("ba_stage1_open_early_v1", datetime.now(timezone.utc).isoformat()))
        stage1_dec15_migration = db.execute(
            "SELECT 1 FROM app_migrations WHERE name='ba_stage1_start_dec15_v1'"
        ).fetchone()
        if not stage1_dec15_migration:
            stage1_start = "2026-12-15T00:00:00+07:00"
            db.execute("UPDATE ba_stage_settings SET start_at=? WHERE stage='Stage 1'", (stage1_start,))
            db.execute("UPDATE ba_missions SET starts_at=? WHERE stage='Stage 1' AND is_active=1",
                       (stage1_start,))
            db.execute("INSERT INTO app_migrations(name,applied_at) VALUES(?,?)",
                       ("ba_stage1_start_dec15_v1", datetime.now(timezone.utc).isoformat()))
        order_columns = {row[1] for row in db.execute("PRAGMA table_info(orders)")}
        if "sheets_synced_at" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN sheets_synced_at TEXT")
        if "sheets_claimed_at" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN sheets_claimed_at TEXT")
        if "qris_amount" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN qris_amount INTEGER")
        if "qris_expires_at" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN qris_expires_at TEXT")
        # Older databases required every order to retain a live account FK.
        # Make that FK nullable with ON DELETE SET NULL so a deleted BA account
        # cannot erase the payment/order history tied to it.
        order_info = db.execute("PRAGMA table_info(orders)").fetchall()
        user_id_column = next((column for column in order_info if column["name"] == "user_id"), None)
        user_id_fk = next((row for row in db.execute("PRAGMA foreign_key_list(orders)")
                           if row["from"] == "user_id"), None)
        if user_id_column and (user_id_column["notnull"] or not user_id_fk or user_id_fk["on_delete"].upper() != "SET NULL"):
            db.commit()
            db.execute("PRAGMA foreign_keys=OFF")
            try:
                db.execute("BEGIN IMMEDIATE")
                db.execute("""CREATE TABLE orders_rebuild (
                    id TEXT PRIMARY KEY,
                    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    package TEXT NOT NULL,
                    amount INTEGER NOT NULL,
                    discount_amount INTEGER NOT NULL DEFAULT 0,
                    voucher_code TEXT,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    midtrans_token TEXT,
                    midtrans_redirect_url TEXT,
                    created_at TEXT NOT NULL,
                    paid_at TEXT,
                    email_sent_at TEXT,
                    sheets_synced_at TEXT,
                    sheets_claimed_at TEXT,
                    qris_amount INTEGER,
                    qris_expires_at TEXT
                )""")
                order_columns = [column["name"] for column in order_info]
                quoted_columns = ",".join('"' + name.replace('"', '""') + '"' for name in order_columns)
                db.execute(f"INSERT INTO orders_rebuild ({quoted_columns}) SELECT {quoted_columns} FROM orders")
                db.execute("DROP TABLE orders")
                db.execute("ALTER TABLE orders_rebuild RENAME TO orders")
                db.execute("CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id,created_at DESC)")
                db.execute("CREATE INDEX IF NOT EXISTS idx_orders_qris_fifo ON orders(status,qris_amount,created_at)")
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.execute("PRAGMA foreign_keys=ON")
        # Discard the archive from the previous BA-removal flow; deleted BA
        # referral records must not persist outside the orders that used them.
        db.execute("DROP TABLE IF EXISTS ba_referral_code_archive")
        db.execute("CREATE INDEX IF NOT EXISTS idx_orders_qris_fifo ON orders(status,qris_amount,created_at)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_qris_events_status ON qris_notification_events(status,received_at DESC)")

        # Move old, unverified registrations out of the main account table.
        # Existing rows with orders are retained so foreign-key relationships
        # and historical transactions are never disturbed.
        now = datetime.now(timezone.utc)
        pending_expiry_limit = now + PENDING_REGISTRATION_TTL
        legacy_unverified = db.execute("""SELECT u.* FROM users u
            WHERE u.is_verified=0
            AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.user_id=u.id)""").fetchall()
        for legacy in legacy_unverified:
            old_expiry = None
            try:
                if legacy["verify_expires_at"]:
                    old_expiry = datetime.fromisoformat(legacy["verify_expires_at"])
                    if old_expiry.tzinfo is None:
                        old_expiry = old_expiry.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                old_expiry = None
            # A legacy emailed token may continue to work for at most the new
            # staging window. Expired or absent tokens can be resent.
            usable_old_token = bool(legacy["verify_token_hash"] and old_expiry and old_expiry > now)
            expiry = min(old_expiry, pending_expiry_limit) if usable_old_token else pending_expiry_limit
            db.execute("""INSERT OR IGNORE INTO pending_users
                (full_name,school,phone,email,password_hash,verify_token_hash,expires_at,created_at)
                VALUES(?,?,?,?,?,?,?,?)""",
                (legacy["full_name"], legacy["school"], legacy["phone"], legacy["email"],
                 legacy["password_hash"], legacy["verify_token_hash"] if usable_old_token else None,
                 expiry.isoformat(), legacy["created_at"]))
            db.execute("DELETE FROM users WHERE id=? AND is_verified=0", (legacy["id"],))

        db.execute("DELETE FROM pending_users WHERE expires_at<=?", (now.isoformat(),))
        try:
            vouchers = json.loads(app.config.get("INTO_VOUCHERS_JSON", "{}"))
            if not isinstance(vouchers, dict):
                raise ValueError("Voucher config harus berupa object JSON")
            for code, info in vouchers.items():
                if not isinstance(info, dict):
                    raise ValueError(f"Konfigurasi voucher {code} tidak valid")
                discount = int(info["discount_amount"])
                limit = info.get("usage_limit")
                limit = None if limit is None else int(limit)
                referral_type = str(info.get("referral_type", "other")).lower()
                expires = datetime.fromisoformat(str(info["expires_at"]))
                if (not str(code).strip() or discount < 0 or (limit is not None and limit < 0)
                        or referral_type not in {"school", "other"}):
                    raise ValueError(f"Konfigurasi voucher {code} tidak valid")
                if expires.tzinfo is None:
                    expires = expires.replace(tzinfo=timezone.utc)
                db.execute("""INSERT INTO vouchers(code,discount_amount,expires_at,active,referral_type,usage_limit)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET
                    discount_amount=excluded.discount_amount, expires_at=excluded.expires_at,
                    active=excluded.active, referral_type=excluded.referral_type, usage_limit=excluded.usage_limit""",
                    (str(code).strip().upper(), discount, expires.isoformat(),
                     int(bool(info.get("active", True))), referral_type, limit))
        except (ValueError, TypeError, KeyError, AttributeError):
            app.logger.exception("INTO_VOUCHERS_JSON is invalid; voucher configuration skipped")
        # This example code is always expired, including on databases from earlier deployments.
        db.execute("""INSERT INTO vouchers(code,discount_amount,expires_at,active,usage_limit)
            VALUES(?,?,?,?,0) ON CONFLICT(code) DO UPDATE SET discount_amount=0,
            expires_at=excluded.expires_at,active=0,usage_limit=0""",
            ("HOTSALESMANSA", 0, "2020-01-01T00:00:00+00:00", 0))


def ticket_pricing(db, now=None):
    """Return the currently effective phase and authoritative server-side prices."""
    settings = db.execute("SELECT mode,manual_phase FROM ticket_pricing_settings WHERE id=1").fetchone()
    if not settings:
        phase, mode = "Normal", "manual"
    else:
        phase, mode = settings["manual_phase"], settings["mode"]
    manual_phase = phase
    if mode == "manual" and phase == TICKET_NOT_FOR_SALE:
        return {
            "phase": TICKET_NOT_FOR_SALE, "mode": mode, "manual_phase": manual_phase,
            "prices": {name: 0 for name in PACKAGES},
            "referral_prices": {kind: {name: 0 for name in PACKAGES} for kind in ("school", "ba")},
            "schedule_active": True, "tickets_available": False,
        }
    if phase not in PACKAGE_PHASES:
        phase = "Normal"
    now = now or datetime.now(timezone.utc)
    schedule_active = mode != "automatic"
    if mode == "automatic":
        rows = db.execute("""SELECT phase,starts_at,ends_at FROM ticket_phase_prices
            WHERE starts_at IS NOT NULL AND ends_at IS NOT NULL""").fetchall()
        active = set()
        for row in rows:
            try:
                start = datetime.fromisoformat(row["starts_at"])
                end = datetime.fromisoformat(row["ends_at"])
            except (TypeError, ValueError):
                continue
            if start <= now < end:
                active.add(row["phase"])
        if len(active) == 1:
            phase = next(iter(active))
            schedule_active = True
    prices = {name: PHASE_DEFAULT_PRICES[phase][name] for name in PACKAGES}
    for row in db.execute("SELECT package,price FROM ticket_phase_prices WHERE phase=?", (phase,)):
        if row["package"] in PACKAGES:
            prices[row["package"]] = row["price"]
    referral_prices = {
        kind: dict(REFERRAL_DEFAULT_PRICES[kind][phase]) for kind in ("school", "ba")
    }
    for row in db.execute(
        "SELECT referral_type,package,price FROM ticket_phase_referral_prices WHERE phase=?", (phase,)
    ):
        if row["referral_type"] in referral_prices and row["package"] in PACKAGES:
            referral_prices[row["referral_type"]][row["package"]] = row["price"]
    return {"phase": phase, "mode": mode, "manual_phase": manual_phase,
            "prices": prices, "referral_prices": referral_prices,
            "schedule_active": schedule_active, "tickets_available": True}


def _phase_datetime_local(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=JAKARTA)
    return parsed.astimezone(timezone.utc).isoformat()


def _csrf_valid():
    supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")
    return bool(supplied and expected and hmac.compare_digest(supplied, expected))


def csrf_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not _csrf_valid():
            return jsonify(message="Sesi kamu sudah berakhir. Muat ulang halaman, lalu coba lagi."), 400
        return fn(*args, **kwargs)
    return wrapped


def login_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        user_id = session.get("user_id")
        if not user_id:
            return jsonify(message="Masuk dulu untuk melanjutkan."), 401
        with _db() as db:
            user = db.execute(
                "SELECT is_verified,full_name,role FROM users WHERE id=?", (user_id,)
            ).fetchone()
        if not user or not user["is_verified"]:
            session.clear()
            return jsonify(message="Verifikasi emailmu dulu. Buka tautan yang kami kirim untuk mengaktifkan akun."), 403
        session["user_name"] = user["full_name"]
        session["role"] = user["role"]
        return fn(*args, **kwargs)
    return wrapped


def _send_email(to, subject, text_body, html_body):
    host = current_app.config.get("SMTP_HOST", "").strip()
    if not host:
        raise RuntimeError("Email belum dikonfigurasi. Isi SMTP_HOST dan pengaturan SMTP.")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = current_app.config.get("MAIL_FROM", current_app.config.get("SMTP_USER", ""))
    msg["To"] = to
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    with smtplib.SMTP(host, int(current_app.config.get("SMTP_PORT", "587")), timeout=20) as smtp:
        smtp.starttls()
        username = current_app.config.get("SMTP_USER", "")
        password = current_app.config.get("SMTP_PASSWORD", "")
        if username:
            if host.lower() == "smtp.gmail.com":
                # Google displays App Passwords with optional grouping spaces.
                password = "".join(password.split())
                if len(password) != 16:
                    raise RuntimeError(
                        "SMTP_PASSWORD untuk Gmail harus berupa App Password Google 16 karakter, "
                        "bukan password login Gmail biasa."
                    )
            try:
                smtp.login(username, password)
            except (smtplib.SMTPAuthenticationError, smtplib.SMTPServerDisconnected) as exc:
                if host.lower() == "smtp.gmail.com":
                    raise RuntimeError(
                        "Gmail menolak autentikasi SMTP. Pastikan SMTP_USER benar, "
                        "2-Step Verification aktif, dan SMTP_PASSWORD berisi App Password yang masih berlaku."
                    ) from exc
                raise
        smtp.send_message(msg)


def public_base_url():
    """Return the canonical public origin, ignoring a stale localhost setting on production."""
    configured = current_app.config.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    hostname = request.host.split(":", 1)[0].strip("[]").lower()
    localhost_hosts = {"localhost", "127.0.0.1", "::1"}
    pythonanywhere_hosts = {
        "tickyinto2027.pythonanywhere.com",
        "into2027.pythonanywhere.com",  # legacy deployment hostname
    }
    canonical_hosts = {"intougm2027.com", "www.intougm2027.com"}

    # Prefer the custom production domain for links generated by requests served
    # on that domain, even when a copied deployment .env still names the old host.
    if hostname in canonical_hosts:
        configured_host = configured.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0].lower()
        if not configured or configured_host in localhost_hosts | pythonanywhere_hosts | canonical_hosts:
            return "https://www.intougm2027.com"

    # The deployment can accidentally inherit PUBLIC_BASE_URL=http://localhost:5000
    # from a copied local .env. Prefer the known public host in that case (or when
    # the setting still names the other legacy PythonAnywhere hostname).
    if hostname in pythonanywhere_hosts:
        configured_host = configured.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0].lower()
        if not configured or configured_host in localhost_hosts | pythonanywhere_hosts:
            return f"https://{hostname}"
    if configured:
        if not configured.startswith(("https://", "http://")):
            raise RuntimeError("PUBLIC_BASE_URL harus menggunakan http:// atau https://")
        return configured
    if hostname not in localhost_hosts:
        raise RuntimeError("PUBLIC_BASE_URL wajib diisi untuk pengiriman tautan pada deployment.")
    return request.url_root.rstrip("/")


def _app_url(endpoint, **kwargs):
    return public_base_url() + url_for(endpoint, **kwargs)


@store.get("/api/auth/csrf")
def csrf_token():
    token = session.setdefault("csrf_token", secrets.token_urlsafe(32))
    return jsonify(csrf_token=token)


def _create_account(data):
    name, school = str(data.get("full_name", "")).strip(), str(data.get("school", "")).strip()
    phone, email = str(data.get("phone", "")).strip(), str(data.get("email", "")).strip().lower()
    password, confirm = str(data.get("password", "")), str(data.get("confirm_password", ""))
    if not all((name, school, phone, email, password, confirm)):
        return "Lengkapi semua kolom pendaftaran dulu, ya.", 400
    if len(name) > 120 or len(school) > 140 or len(phone) > 24 or len(password) < 5 or len(password) > 256:
        return "Periksa kembali datamu. Kata sandi harus berisi minimal 5 karakter.", 400
    if not _valid_email(email):
        return "Format emailnya belum tepat. Coba periksa lagi.", 400
    if not _valid_phone(phone):
        return "Nomor WhatsApp atau teleponnya belum tepat. Coba periksa lagi.", 400
    if password != confirm:
        return "Kata sandinya belum sama. Periksa kolom konfirmasi.", 400
    if data.get("consent") != "on":
        return "Centang persetujuan penggunaan data untuk melanjutkan.", 400
    raw_token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    expires = (now + PENDING_REGISTRATION_TTL).isoformat()
    with _db() as db:
        if db.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            return "Email ini sudah terdaftar. Coba masuk atau gunakan email lain.", 400
    password_hash = _hash_password(password)
    try:
        with _db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM pending_users WHERE expires_at<=?", (now.isoformat(),))
            registered = db.execute(
                "SELECT 1 FROM users WHERE email=?", (email,)
            ).fetchone()
            if registered:
                return "Email ini sudah terdaftar. Coba masuk atau gunakan email lain.", 400
            db.execute(
                """INSERT INTO pending_users
                (full_name,school,phone,email,password_hash,verify_token_hash,expires_at,created_at)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(email) DO UPDATE SET
                  full_name=excluded.full_name, school=excluded.school,
                  phone=excluded.phone, password_hash=excluded.password_hash,
                  verify_token_hash=excluded.verify_token_hash,
                  expires_at=excluded.expires_at, created_at=excluded.created_at""",
                (
                    name,
                    school,
                    phone,
                    email,
                    password_hash,
                    hashlib.sha256(raw_token.encode()).hexdigest(),
                    expires,
                    now.isoformat(),
                ),
            )
            db.execute("INSERT OR IGNORE INTO school_referrals(school,active,created_at) VALUES(?,0,?)",
                       (school, now.isoformat()))
    except sqlite3.IntegrityError:
        return "Email ini sudah terdaftar. Coba masuk atau gunakan email lain.", 400
    try:
        link = _app_url("store.verify_email_api_get", token=raw_token)
        _send_email(
            email,
            "Aktifkan akun InTO UGM 2027",
            (
                f"Halo {name}, buka tautan ini dalam {PENDING_REGISTRATION_TTL_MINUTES} menit "
                f"untuk mengaktifkan akunmu: {link}"
            ),
            render_template(
                "emails/verify.html", name=name, verify_url=link,
            ),
        )
    except RuntimeError as exc:
        current_app.logger.exception("Verification email delivery failed")
        return (
            f"Pendaftaran tersimpan sementara selama {PENDING_REGISTRATION_TTL_MINUTES} menit, "
            "tetapi email verifikasi belum terkirim. Coba kirim ulang dari halaman masuk. "
            "Jika masih belum masuk, hubungi panitia."
        ), 503
    except (smtplib.SMTPException, OSError):
        current_app.logger.exception("Verification email delivery failed")
        return (
            f"Pendaftaran tersimpan sementara selama {PENDING_REGISTRATION_TTL_MINUTES} menit, "
            "tetapi email verifikasi belum terkirim. Coba kirim ulang dari halaman masuk. "
            "Jika masih belum masuk, hubungi panitia."
        ), 503
    return (
        "Akunmu hampir siap. Cek email untuk mengaktifkannya sebelum masuk."
    ), 201


@store.post("/api/register")
@store.post("/api/auth/register")
@csrf_required
def register():
    message, status = _create_account(_json_object())
    return jsonify(message=message), status


@store.get("/akun/<view>")
def auth_page(view):
    if view not in {"login", "register"}:
        return redirect(url_for("home"))
    session["auth_view"] = view
    return redirect(url_for("home"))


@store.post("/akun/register")
@csrf_required
def register_form():
    message, status = _create_account(request.form)
    session["auth_view"] = "register"
    session["auth_notice"] = message
    session["auth_notice_state"] = "success" if status == 201 else "error"
    session["auth_email"] = request.form.get("email", "").strip()[:254]
    return redirect(url_for("home", _anchor="daftar"))


@store.post("/api/auth/resend-verification")
@csrf_required
def resend_verification():
    data = _json_object()
    email = str(data.get("email", "")).strip().lower()
    now = datetime.now(timezone.utc)
    raw_token = secrets.token_urlsafe(32)
    expires = (now + PENDING_REGISTRATION_TTL).isoformat()
    expired_pending = False
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        expired_pending = (
            db.execute(
                "SELECT 1 FROM pending_users WHERE email=? AND expires_at<=?",
                (email, now.isoformat()),
            ).fetchone()
            is not None
        )
        db.execute("DELETE FROM pending_users WHERE expires_at<=?", (now.isoformat(),))
        user = db.execute(
            "SELECT id,full_name FROM pending_users WHERE email=? AND expires_at>?",
            (email, now.isoformat()),
        ).fetchone()
        if user:
            db.execute(
                "UPDATE pending_users SET verify_token_hash=?,expires_at=? WHERE id=?",
                (hashlib.sha256(raw_token.encode()).hexdigest(), expires, user["id"]),
            )
        else:
            # Compatibility for old unverified accounts tied to an existing
            # order; new registrations never enter this branch.
            legacy_user = db.execute(
                "SELECT id,full_name FROM users WHERE email=? AND is_verified=0",
                (email,),
            ).fetchone()
            if legacy_user:
                user = legacy_user
                db.execute(
                    "UPDATE users SET verify_token_hash=?,verify_expires_at=? WHERE id=?",
                    (hashlib.sha256(raw_token.encode()).hexdigest(), expires, user["id"]),
                )
    if user:
        try:
            link = _app_url("store.verify_email_api_get", token=raw_token)
            _send_email(
                email,
                "Aktifkan akun InTO UGM 2027",
                f"Buka tautan ini dalam {PENDING_REGISTRATION_TTL_MINUTES} menit untuk mengaktifkan akunmu: {link}",
                render_template(
                    "emails/verify.html", name=user["full_name"], verify_url=link,
                ),
            )
        except RuntimeError as exc:
            current_app.logger.exception("Verification resend failed")
            return jsonify(message="Email verifikasi belum terkirim. Coba lagi sebentar atau hubungi panitia."), 503
        except (smtplib.SMTPException, OSError):
            current_app.logger.exception("Verification resend failed")
            return jsonify(message="Email verifikasi belum terkirim. Coba lagi sebentar atau hubungi panitia."), 503
    elif expired_pending:
        return jsonify(message="Tautan pendaftaran sudah kedaluwarsa. Daftar ulang untuk meminta tautan baru."), 400
    return jsonify(message="Jika email terdaftar dan belum diverifikasi, tautan aktivasi sudah kami kirim.")


def _verify_registration_token(raw_token):
    if not isinstance(raw_token, str) or not raw_token or len(raw_token) > 256:
        return None
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    now = datetime.now(timezone.utc)
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM pending_users WHERE expires_at<=?", (now.isoformat(),))
        pending = db.execute(
            "SELECT * FROM pending_users WHERE verify_token_hash=?", (token_hash,)
        ).fetchone()
        if pending:
            try:
                expiry = datetime.fromisoformat(pending["expires_at"])
                if expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                expiry = now - timedelta(seconds=1)
            if expiry <= now:
                db.execute("DELETE FROM pending_users WHERE id=?", (pending["id"],))
                return None
            try:
                cursor = db.execute(
                    """INSERT INTO users
                    (full_name,school,phone,email,password_hash,is_verified,
                     verify_token_hash,verify_expires_at,created_at)
                    VALUES(?,?,?,?,?,1,NULL,NULL,?)""",
                    (
                        pending["full_name"],
                        pending["school"],
                        pending["phone"],
                        pending["email"],
                        pending["password_hash"],
                        pending["created_at"],
                    ),
                )
            except sqlite3.IntegrityError:
                # A main-table account may have been created through a legacy
                # path while this registration was pending. Do not overwrite it.
                db.execute("DELETE FROM pending_users WHERE id=?", (pending["id"],))
                return None
            db.execute(
                "DELETE FROM pending_users WHERE id=? AND verify_token_hash=?",
                (pending["id"], token_hash),
            )
            user_id = cursor.lastrowid
            return {"id": user_id, "name": pending["full_name"], "email": pending["email"]}

        # Preserve old verification links only for pre-refactor rows that have
        # transaction history and therefore cannot be moved out of users.
        legacy = db.execute(
            "SELECT id,full_name,email,verify_expires_at FROM users "
            "WHERE verify_token_hash=? AND is_verified=0",
            (token_hash,),
        ).fetchone()
        if not legacy or not legacy["verify_expires_at"]:
            return None
        try:
            expiry = datetime.fromisoformat(legacy["verify_expires_at"])
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return None
        if expiry <= now:
            db.execute(
                "UPDATE users SET verify_token_hash=NULL,verify_expires_at=NULL WHERE id=?",
                (legacy["id"],),
            )
            return None
        db.execute(
            "UPDATE users SET is_verified=1,verify_token_hash=NULL,verify_expires_at=NULL WHERE id=?",
            (legacy["id"],),
        )
        return {"id": legacy["id"], "name": legacy["full_name"], "email": legacy["email"]}


@store.post("/api/verify-email")
@store.post("/api/auth/verify-email")
def verify_email_api():
    token = _json_object().get("token", "")
    user = _verify_registration_token(token)
    if not user:
        return jsonify(
            message=(
                "Tautan ini sudah tidak berlaku. Daftar ulang untuk meminta tautan verifikasi yang baru."
            )
        ), 400
    return jsonify(message="Emailmu sudah terverifikasi. Sekarang kamu bisa masuk."), 200


@store.get("/api/verify-email")
def verify_email_api_get():
    user = _verify_registration_token(request.args.get("token", ""))
    if not user:
        return render_template("verify_result.html", success=False), 400
    return render_template("verify_result.html", success=True)


@store.get("/verifikasi-email/<token>")
def verify_email(token):
    return redirect(url_for("store.verify_email_api_get", token=token), code=302)


@store.post("/api/login")
@store.post("/api/auth/login")
@csrf_required
def login():
    data = _json_object()
    email, password = str(data.get("email", "")).strip().lower(), str(data.get("password", ""))
    if len(email) > 254:
        return jsonify(message="Email atau kata sandinya belum cocok. Coba periksa lagi."), 401
    with _db() as db:
        user = db.execute(
            "SELECT id,full_name,email,password_hash,is_verified,role FROM users WHERE email=?",
            (email,),
        ).fetchone()
    if not user:
        if len(password) <= 256:
            _verify_password(_DUMMY_PASSWORD_HASH, password)
        return jsonify(message="Email atau kata sandinya belum cocok. Coba periksa lagi."), 401
    if not user["is_verified"]:
        return jsonify(message="Email atau kata sandinya belum cocok. Coba periksa lagi."), 401
    if len(password) > 256:
        return jsonify(message="Email atau kata sandinya belum cocok. Coba periksa lagi."), 401
    password_hash = user["password_hash"]
    password_matches, needs_upgrade = _verify_password(password_hash, password)
    if not password_matches:
        return jsonify(message="Email atau kata sandinya belum cocok. Coba periksa lagi."), 401
    if needs_upgrade:
        with _db() as db:
            db.execute("UPDATE users SET password_hash=? WHERE id=? AND password_hash=?",
                       (_hash_password(password), user["id"], password_hash))
    session.clear()
    session["user_id"] = user["id"]
    session["user_name"] = user["full_name"]
    session["role"] = user["role"]
    session["csrf_token"] = secrets.token_urlsafe(32)
    session.permanent = True
    profile = {"id": user["id"], "name": user["full_name"], "email": user["email"], "role": user["role"]}
    return jsonify(message="Berhasil masuk.", name=user["full_name"], user=profile,
                   csrf_token=session["csrf_token"])


@store.post("/akun/login")
@csrf_required
def login_form():
    email = str(request.form.get("email", "")).strip().lower()
    password = str(request.form.get("password", ""))
    if len(email) > 254:
        session["auth_notice"] = "Akun tidak ditemukan atau belum terdaftar"
        session["auth_email"] = email[:254]
        session["auth_view"] = "login"
        return redirect(url_for("home"))
    with _db() as db:
        user = db.execute(
            "SELECT id,full_name,email,password_hash,is_verified,role "
            "FROM users WHERE email=?",
            (email,),
        ).fetchone()
    if not user:
        if len(password) <= 256:
            _verify_password(_DUMMY_PASSWORD_HASH, password)
        session["auth_notice"] = "Akun tidak ditemukan atau belum terdaftar"
        session["auth_email"] = email
        session["auth_view"] = "login"
        return redirect(url_for("home"))
    if not user["is_verified"]:
        session["auth_notice"] = "Akun tidak ditemukan atau belum terdaftar"
        session["auth_email"] = email
        session["auth_view"] = "login"
        return redirect(url_for("home"))
    if len(password) > 256:
        password_matches = False
    else:
        password_hash = user["password_hash"]
        password_matches, needs_upgrade = _verify_password(password_hash, password)
    if not password_matches:
        session["auth_notice"] = "Email atau kata sandinya belum cocok. Coba periksa lagi."
        session["auth_email"] = email
        session["auth_view"] = "login"
        return redirect(url_for("home"))
    pending_package = session.get("pending_package")
    pending_package = LEGACY_PACKAGE_ALIASES.get(pending_package, pending_package)
    session.clear()
    session["user_id"] = user["id"]
    session["user_name"] = user["full_name"]
    session["role"] = user["role"]
    session["csrf_token"] = secrets.token_urlsafe(32)
    if pending_package in PACKAGES:
        session["pending_package"] = pending_package
    session.permanent = True
    return redirect(url_for("home", _anchor="profile"))


@store.get("/mulai/<path:package_name>")
def start_package(package_name):
    package_name = LEGACY_PACKAGE_ALIASES.get(package_name, package_name)
    if package_name not in PACKAGES:
        return redirect(url_for("home", _anchor="paket"))
    with _db() as db:
        if not ticket_pricing(db)["tickets_available"]:
            return redirect(url_for("home", _anchor="paket"))
    session["pending_package"] = package_name
    user_id = session.get("user_id")
    if user_id:
        with _db() as db:
            user = db.execute("SELECT is_verified FROM users WHERE id=?", (user_id,)).fetchone()
        if user and user["is_verified"]:
            return redirect(url_for("home", _anchor="paket"))
        session.clear()
        session["pending_package"] = package_name
    session["auth_view"] = "login"
    return redirect(url_for("home", _anchor="paket"))


@store.post("/api/auth/logout")
@csrf_required
def logout():
    session.clear()
    return jsonify(message="Kamu sudah keluar dari akun.")


@store.get("/api/auth/me")
def me():
    user_id = session.get("user_id")
    if not user_id:
        return jsonify(authenticated=False)
    with _db() as db:
        user = db.execute(
            "SELECT email,full_name,school,is_verified,role FROM users WHERE id=?", (user_id,)
        ).fetchone()
    if not user or not user["is_verified"]:
        session.clear()
        return jsonify(authenticated=False)
    session["user_name"] = user["full_name"]
    session["role"] = user["role"]
    return jsonify(authenticated=True, name=user["full_name"], email=user["email"],
                   school=user["school"], role=user["role"])


def _school_match_key(school):
    return " ".join(str(school or "").split()).casefold()


def _voucher(db, code, subtotal, package_name, phase, buyer_school=""):
    code = code.strip().upper()
    if not code:
        return "", 0, "", True
    ba_code = db.execute("""SELECT c.ba_user_id,u.school AS ba_school
        FROM ba_referral_codes c JOIN users u ON u.id=c.ba_user_id
        WHERE c.code=? COLLATE NOCASE AND c.active=1""", (code,)).fetchone()
    if ba_code:
        if (not _school_match_key(buyer_school) or
                _school_match_key(buyer_school) != _school_match_key(ba_code["ba_school"])):
            return code, 0, "Kode referral BA hanya dapat digunakan oleh peserta dari sekolah yang sama.", False
        if phase in {"Early Bird", "Sosialisasi"}:
            return code, 0, "Kode referral BA mulai berlaku pada fase Presale.", False
        referral = db.execute("""SELECT price FROM ticket_phase_referral_prices
            WHERE referral_type='ba' AND phase=? AND package=?""", (phase, package_name)).fetchone()
        referral_price = referral["price"] if referral else 0
        if referral_price <= 0 or referral_price > subtotal:
            return code, 0, "Kode referral BA tidak tersedia untuk paket pada fase ini.", False
        return code, subtotal - referral_price, "Kode referral BA berhasil dipakai.", True
    school_code = db.execute(
        "SELECT id,active,school FROM school_referrals WHERE referral_code=? COLLATE NOCASE", (code,)
    ).fetchone()
    if school_code and not school_code["active"]:
        return code, 0, "Kode referral sekolah ini sedang tidak aktif.", False
    row = db.execute(
        "SELECT discount_amount,expires_at,active,usage_limit,referral_type FROM vouchers WHERE code=?",
        (code,),
    ).fetchone()
    if not row:
        return code, 0, "Kode voucher belum bisa digunakan. Periksa lagi kodenya.", False
    try:
        expires = datetime.fromisoformat(row["expires_at"])
    except ValueError:
        current_app.logger.error("Invalid expiry date stored for voucher %s", code)
        return code, 0, "Kode voucher belum bisa digunakan. Periksa lagi kodenya.", False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if not row["active"] or expires <= datetime.now(timezone.utc):
        return code, 0, "Masa berlaku kode voucher ini sudah habis.", False
    if phase == "Sosialisasi" and row["referral_type"] != "school":
        return code, 0, "Fase Sosialisasi hanya menerima kode referral sekolah.", False
    if row["usage_limit"] is not None:
        pending_now = datetime.now(timezone.utc).isoformat()
        used = db.execute("""SELECT COUNT(*) FROM orders WHERE voucher_code=? AND
            (status='PAID' OR (status IN ('PENDING','PARTIAL') AND qris_expires_at>?))""",
                           (code, pending_now)).fetchone()[0]
        if used >= row["usage_limit"]:
            return code, 0, "Kuota kode voucher ini sudah terpakai semua.", False
    if row["referral_type"] == "school":
        custom_referral = db.execute("""SELECT price,active FROM school_referral_prices
            WHERE school=? COLLATE NOCASE AND phase=? AND package=?""",
            (school_code["school"] if school_code else "", phase, package_name)).fetchone()
        custom_price_active = bool(custom_referral and custom_referral["active"])
        if custom_price_active:
            referral_price = custom_referral["price"]
        else:
            referral = db.execute("""SELECT price FROM ticket_phase_referral_prices
                WHERE referral_type='school' AND phase=? AND package=?""", (phase, package_name)).fetchone()
            referral_price = referral["price"] if referral else 0
        if referral_price < 0 or (not custom_price_active and referral_price <= 0) or referral_price > subtotal:
            return code, 0, "Kode referral sekolah tidak tersedia untuk paket pada fase ini.", False
        return code, subtotal - referral_price, "Kode referral sekolah berhasil dipakai.", True

    discount = min(subtotal, row["discount_amount"])
    return code, discount, "Kode voucher berhasil dipakai.", True


def ba_mission_progress(db, ba_user_id, *, now=None):
    """Calculate eligible mission progress and sequential stage deadline gates."""
    stage_weights = {"Stage 1": 30, "Stage 2": 30, "Stage 3": 40}
    auto_referral_missions = {
        "stage-1-quest-1": "Stage 1",
        "stage-2-quest-1": "Stage 2",
        "stage-3-quest-1": "Stage 3",
    }
    referral_targets = {"Stage 1": 5, "Stage 2": 5, "Stage 3": 5}
    rows = [dict(row) for row in db.execute("""SELECT m.mission_key,m.stage,s.status,s.reviewed_at
        FROM ba_missions m LEFT JOIN ba_mission_submissions s
          ON s.mission_key=m.mission_key AND s.ba_user_id=?
        WHERE m.is_active=1""", (ba_user_id,)).fetchall()]
    settings = {row["stage"]: row for row in db.execute(
        "SELECT stage,start_at,end_at FROM ba_stage_settings").fetchall()}
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    stage_rows = {stage: [] for stage in stage_weights}
    for row in rows:
        if row["stage"] in stage_rows:
            stage_rows[row["stage"]].append(row)

    stage_deadlines = {}
    stage_starts = {}
    for stage in stage_weights:
        try:
            start = datetime.fromisoformat(settings[stage]["start_at"])
            deadline = datetime.fromisoformat(settings[stage]["end_at"])
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            stage_starts[stage] = start.astimezone(timezone.utc)
            stage_deadlines[stage] = deadline.astimezone(timezone.utc)
        except (KeyError, TypeError, ValueError):
            stage_starts[stage] = None
            stage_deadlines[stage] = None

    # Count distinct paying customers by the timestamp their order became PAID.
    # Old/inactive BA codes remain attributable to the BA who owned them.
    referral_buyers = {stage: set() for stage in stage_weights}
    first_referral_paid_at = {}
    referral_orders = db.execute("""SELECT o.user_id,o.paid_at
        FROM orders o JOIN ba_referral_codes c ON c.code=o.voucher_code
        WHERE c.ba_user_id=? AND o.status='PAID' AND o.user_id IS NOT NULL
          AND o.user_id<>? AND o.paid_at IS NOT NULL""", (ba_user_id, ba_user_id)).fetchall()
    for referral_order in referral_orders:
        paid_at = _as_utc_datetime(referral_order["paid_at"])
        if paid_at == datetime.max.replace(tzinfo=timezone.utc):
            continue
        for stage in stage_weights:
            start, deadline = stage_starts[stage], stage_deadlines[stage]
            if start and deadline and start <= paid_at <= deadline:
                referral_buyers[stage].add(referral_order["user_id"])
                previous = first_referral_paid_at.get(stage)
                if previous is None or paid_at < _as_utc_datetime(previous):
                    first_referral_paid_at[stage] = referral_order["paid_at"]

    referral_counts = {stage: len(buyers) for stage, buyers in referral_buyers.items()}
    # Invitation quests are fulfilled by the configured number of distinct paying
    # customers in that stage; no evidence upload or admin review is needed.
    for row in rows:
        stage = auto_referral_missions.get(row["mission_key"])
        if stage and referral_counts[stage] >= referral_targets[stage]:
            row["status"] = "APPROVED"
            row["reviewed_at"] = first_referral_paid_at.get(stage)

    complete_by_deadline = {}
    for stage, missions in stage_rows.items():
        deadline = stage_deadlines[stage]
        complete_by_deadline[stage] = bool(missions and deadline) and all(
            row["status"] == "APPROVED" and row["reviewed_at"] and
            _as_utc_datetime(row["reviewed_at"]) <= deadline
            for row in missions
        )

    stage1_complete = complete_by_deadline["Stage 1"]
    stage2_complete = stage1_complete and complete_by_deadline["Stage 2"]
    stage3_complete = stage2_complete and complete_by_deadline["Stage 3"]
    stage1_locked = bool(stage_deadlines["Stage 1"] and now > stage_deadlines["Stage 1"] and not stage1_complete)
    stage2_locked = (not stage1_complete or bool(
        stage_deadlines["Stage 2"] and now > stage_deadlines["Stage 2"] and not complete_by_deadline["Stage 2"]))
    stage2_deadline_missed = bool(
        stage1_complete and stage_deadlines["Stage 2"] and
        now > stage_deadlines["Stage 2"] and not complete_by_deadline["Stage 2"])
    stage3_locked = not stage2_complete

    approved_total = 0
    mission_total = len(rows)
    progress = 0
    stage_counts = {}
    for stage, missions in stage_rows.items():
        total = len(missions)
        if stage == "Stage 1":
            eligible = sum(1 for row in missions if
                row["status"] == "APPROVED" and row["reviewed_at"] and stage_deadlines[stage] and
                _as_utc_datetime(row["reviewed_at"]) <= stage_deadlines[stage])
        elif stage == "Stage 2" and stage1_complete:
            eligible = sum(1 for row in missions if row["status"] == "APPROVED" and row["reviewed_at"] and
                           stage_deadlines[stage] and _as_utc_datetime(row["reviewed_at"]) <= stage_deadlines[stage])
        elif stage == "Stage 3" and stage2_complete:
            eligible = sum(1 for row in missions if row["status"] == "APPROVED" and row["reviewed_at"] and
                           stage_deadlines[stage] and _as_utc_datetime(row["reviewed_at"]) <= stage_deadlines[stage])
        else:
            eligible = 0
        stage_counts[stage] = {"approved": eligible, "total": total}
        approved_total += eligible
        weight = stage_weights[stage]
        if total and weight:
            progress += weight * eligible // total
    return {
        "progress": min(100, progress),
        "approved": approved_total,
        "total": mission_total,
        "stages": stage_counts,
        "stage1_complete_by_deadline": stage1_complete,
        "stage2_complete_by_deadline": stage2_complete,
        "stage3_complete_by_deadline": stage3_complete,
        "stage2_allowed": stage1_complete,
        "stage3_allowed": stage2_complete,
        "stage1_locked": stage1_locked,
        "stage2_locked": stage2_locked,
        "stage2_deadline_missed": stage2_deadline_missed,
        "stage3_locked": stage3_locked,
        "free_ticket_progress": 100 if stage3_complete else 66 if stage2_complete else 33 if stage1_complete else 0,
        "referral_counts": referral_counts,
        "referral_targets": referral_targets,
        "referral_first_paid_at": first_referral_paid_at,
        "referral_mission_stages": auto_referral_missions,
        "stage_deadlines": stage_deadlines,
        "stage_starts": stage_starts,
    }


def _as_utc_datetime(value):
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return datetime.max.replace(tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def ba_discount_progress(db, ba_user_id):
    """Return (discount %, eligible approved missions, total missions)."""
    mission_progress = ba_mission_progress(db, ba_user_id)
    progress = mission_progress["progress"]
    approved_total = mission_progress["approved"]
    mission_total = mission_progress["total"]
    percent = min(100, 50 + progress // 2)
    return percent, approved_total, mission_total


@store.post("/api/vouchers/validate")
@login_required
@csrf_required
def validate_voucher():
    data = _json_object()
    requested_package = str(data.get("package", ""))
    package_name = LEGACY_PACKAGE_ALIASES.get(requested_package, requested_package)
    package = PACKAGES.get(package_name)
    if not package:
        return jsonify(message="Paket ini belum tersedia. Pilih paket yang ada di halaman tiket."), 400
    with _db() as db:
        pricing = ticket_pricing(db)
        if not pricing["tickets_available"]:
            return jsonify(message="Penjualan tiket belum dibuka."), 400
        base_price = pricing["prices"][package_name]
        if base_price <= 0:
            return jsonify(message="Paket ini tidak tersedia pada fase harga yang sedang aktif."), 400
        owner = db.execute("SELECT role,school FROM users WHERE id=?", (session["user_id"],)).fetchone()
        if owner and owner["role"] == "ba":
            discount_percent, approved_missions, mission_total = ba_discount_progress(db, session["user_id"])
            discount = base_price * discount_percent // 100
            return jsonify(
                code="", discount_amount=discount, total=base_price - discount,
                base_price=base_price, phase=pricing["phase"], valid=True,
                automatic_discount=True,
                discount_percent=discount_percent, approved_missions=approved_missions,
                mission_total=mission_total,
                message=f"Diskon akun BA saat ini {discount_percent}%.",
            )
        code, discount, message, valid = _voucher(
            db, str(data.get("code", "")), base_price, package_name, pricing["phase"],
            buyer_school=owner["school"] if owner else "",
        )
        if pricing["phase"] == "Sosialisasi" and not code:
            valid = False
            message = "Fase Sosialisasi hanya dapat dibeli dengan kode referral sekolah."
    return jsonify(
        code=code,
        discount_amount=discount,
        total=base_price - discount,
        base_price=base_price,
        phase=pricing["phase"],
        message=message,
        valid=valid,
    )


@store.post("/api/orders")
@login_required
@csrf_required
def create_order():
    data = _json_object()
    qris_mode = current_app.config.get("QRIS_MODE", "dynamic").strip().lower()
    static_payload = current_app.config.get("QRIS_STATIC_PAYLOAD", "").strip()
    if not current_app.config.get("SMTP_HOST", "").strip() or not current_app.config.get("MAIL_FROM", "").strip():
        return jsonify(
            message=(
                "Pemesanan belum bisa diproses saat ini. Coba lagi nanti atau hubungi panitia."
            )
        ), 503
    if not _valid_whatsapp_group(current_app.config.get("WHATSAPP_GROUP_URL", "")):
        return jsonify(message="Grup WhatsApp peserta belum tersedia. Hubungi panitia untuk bantuan."), 503
    package_name = str(data.get("package", ""))
    package_name = LEGACY_PACKAGE_ALIASES.get(package_name, package_name)
    package = PACKAGES.get(package_name)
    if not package:
        return jsonify(message="Paket ini belum tersedia. Pilih paket lain, ya."), 400
    participants = data.get("participants")
    if not isinstance(participants, list) or len(participants) != package["size"]:
        return jsonify(message=f"Paket {package_name} membutuhkan data untuk {package['size']} peserta."), 400
    clean = []
    for i, person in enumerate(participants, 1):
        if not isinstance(person, dict):
            return jsonify(message=f"Periksa kembali data peserta {i}."), 400
        row = {key: str(person.get(key, "")).strip() for key in ("full_name", "school", "email", "phone")}
        if (not all(row.values()) or len(row["full_name"]) > 120 or len(row["school"]) > 140
                or not _valid_email(row["email"]) or len(row["phone"]) > 24 or not _valid_phone(row["phone"])):
            return jsonify(message=f"Lengkapi nama, sekolah, email, dan WhatsApp peserta {i} dengan benar."), 400
        clean.append(row)
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        pricing = ticket_pricing(db)
        if not pricing["tickets_available"]:
            return jsonify(message="Penjualan tiket belum dibuka."), 400
        base_price = pricing["prices"][package_name]
        if base_price <= 0:
            return jsonify(message="Paket ini tidak tersedia pada fase harga yang sedang aktif."), 400
        owner = db.execute("SELECT email,role,school FROM users WHERE id=? AND is_verified=1", (session["user_id"],)).fetchone()
        if not owner:
            return jsonify(message="Sesi masukmu sudah berakhir. Masuk lagi untuk melanjutkan."), 401
        # Only the account email may receive the receipt for the registering purchaser.
        clean[0]["email"] = owner["email"]
        raw_code = str(data.get("voucher_code", ""))
        automatic_ba_discount = owner["role"] == "ba"
        if pricing["phase"] == "Sosialisasi" and not raw_code.strip() and not automatic_ba_discount:
            return jsonify(message="Fase Sosialisasi hanya dapat dibeli dengan kode referral sekolah."), 400
        if automatic_ba_discount:
            code = ""
            discount_percent, _, _ = ba_discount_progress(db, session["user_id"])
            discount = base_price * discount_percent // 100
            voucher_message = f"Diskon akun BA saat ini {discount_percent}%."
        else:
            code, discount, voucher_message, _voucher_valid = _voucher(
                db, raw_code, base_price, package_name, pricing["phase"],
                buyer_school=owner["school"],
            )
            if code and not _voucher_valid:
                return jsonify(message=voucher_message or "Kode voucher tidak bisa digunakan."), 400
            discount_percent = (discount * 100 // base_price) if base_price else 0
        amount = base_price - discount
        is_free = amount == 0
        qris_image = ""
        if not is_free:
            if qris_mode not in {"dynamic", "static"}:
                return jsonify(message="Konfigurasi QRIS_MODE harus dynamic atau static."), 503
            if not static_payload:
                return jsonify(message="Pembayaran QRIS belum dikonfigurasi oleh panitia."), 503
            try:
                static_payload = validate_static_payload(static_payload)
                qris_payload = (build_dynamic_payload(static_payload, amount)
                                if qris_mode == "dynamic" else static_payload)
                qris_image = qr_data_uri(qris_payload)
            except QRISError as exc:
                current_app.logger.error("QRIS tidak dapat dibuat: %s", exc)
                return jsonify(message="QRIS belum dapat dibuat. Hubungi panitia."), 503
        order_id = "INTO-" + secrets.token_hex(8).upper()
        created = datetime.now(timezone.utc).isoformat()
        expires = None if is_free else (datetime.fromisoformat(created) + timedelta(minutes=10)).isoformat()
        status = "PAID" if is_free else "PENDING"
        db.execute(
            "INSERT INTO orders(id,user_id,package,amount,discount_amount,voucher_code,status,created_at,paid_at,qris_amount,qris_expires_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                order_id,
                session["user_id"],
                package_name,
                amount,
                discount,
                code or None,
                status,
                created,
                created if is_free else None,
                None if is_free else amount,
                expires,
            ),
        )
        db.executemany(
            "INSERT INTO order_participants(order_id,full_name,school,email,phone) "
            "VALUES(?,?,?,?,?)",
            [
                (order_id, p["full_name"], p["school"], p["email"], p["phone"])
                for p in clean
            ],
        )
        db.executemany(
            "INSERT OR IGNORE INTO school_referrals(school,active,created_at) VALUES(?,0,?)",
            [(p["school"], created) for p in clean],
        )
    if is_free:
        email_sent = _create_tickets_and_email(order_id)
        sheets_synced = _sync_paid_order_to_sheets(order_id)
        return jsonify(
            order_id=order_id, amount=0, discount_amount=discount,
            discount_percent=discount_percent, status="PAID", free=True,
            email_sent=bool(email_sent), sheets_synced=bool(sheets_synced),
            voucher_message=voucher_message,
        ), 201
    return jsonify(
        order_id=order_id,
        amount=amount,
        discount_amount=discount,
        discount_percent=discount_percent,
        voucher_message=voucher_message,
        qris_mode=qris_mode,
        qris_image=qris_image,
        qris_expires_at=expires,
        payment_instructions=(
            "Pindai QRIS ini dan bayar sesuai nominal yang tertera."
            if qris_mode == "dynamic"
            else "Pindai QRIS statis ini, masukkan nominal persis seperti yang tertera, lalu bayar."
        ),
    ), 201


def _create_tickets_and_email(order_id):
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        order = db.execute(
            "SELECT o.*,u.full_name AS buyer_name FROM orders o "
            "LEFT JOIN users u ON u.id=o.user_id WHERE o.id=?",
            (order_id,),
        ).fetchone()
        if not order or order["status"] != "PAID":
            return True
        if order["email_sent_at"]:
            return True
        people = db.execute("SELECT * FROM order_participants WHERE order_id=?", (order_id,)).fetchall()
        for p in people:
            if not p["ticket_code"]:
                assigned = False
                for _ in range(20):
                    code = "".join(secrets.choice(TICKET_ALPHABET) for _ in range(6))
                    try:
                        result = db.execute(
                            "UPDATE order_participants SET ticket_code=? "
                            "WHERE id=? AND ticket_code IS NULL",
                            (code, p["id"]),
                        )
                        assigned = result.rowcount == 1
                        break
                    except sqlite3.IntegrityError:
                        continue
                if not assigned:
                    current_app.logger.error("Unable to allocate unique ticket code for participant %s", p["id"])
                    return False
        people = db.execute("SELECT * FROM order_participants WHERE order_id=?", (order_id,)).fetchall()
        if not people:
            current_app.logger.error("Paid order %s has no participants", order_id)
            return False
    group_url = current_app.config.get("WHATSAPP_GROUP_URL", "")
    contact = current_app.config.get("INTO_CONTACT_PERSONS", "Miftah & Steven")
    failed = False
    for person in people:
        if person["email_sent_at"]:
            continue
        now = datetime.now(timezone.utc)
        stale_claim = (now - timedelta(minutes=2)).isoformat()
        with _db() as db:
            claimed = db.execute(
                """UPDATE order_participants SET email_claimed_at=?
                WHERE id=? AND email_sent_at IS NULL
                AND (email_claimed_at IS NULL OR email_claimed_at < ?)""",
                (now.isoformat(), person["id"], stale_claim),
            ).rowcount == 1
        if not claimed:
            continue
        try:
            _send_email(
                person["email"],
                "Tiket resmi InTO UGM 2027 - " + person["ticket_code"],
                (
                    f"Halo {person['full_name']}, pembayaranmu sudah diterima. "
                    f"Kode tiket InTO UGM 2027-mu: {person['ticket_code']}. "
                    f"Grup WhatsApp peserta: {group_url}. Butuh bantuan? Hubungi {contact}."
                ),
                render_template(
                    "emails/ticket.html",
                    person=person,
                    order=order,
                    group_url=group_url,
                    contact=contact,
                ),
            )
            with _db() as db:
                db.execute(
                    "UPDATE order_participants SET email_sent_at=?,email_claimed_at=NULL "
                    "WHERE id=? AND email_sent_at IS NULL",
                    (datetime.now(timezone.utc).isoformat(), person["id"]),
                )
        except (smtplib.SMTPException, OSError, RuntimeError):
            failed = True
            with _db() as db:
                db.execute(
                    "UPDATE order_participants SET email_claimed_at=NULL "
                    "WHERE id=? AND email_sent_at IS NULL",
                    (person["id"],),
                )
            current_app.logger.exception("Ticket email failed for order %s", order_id)
    with _db() as db:
        remaining = db.execute(
            "SELECT COUNT(*) FROM order_participants "
            "WHERE order_id=? AND email_sent_at IS NULL",
            (order_id,),
        ).fetchone()[0]
    if not failed and remaining == 0:
        with _db() as db:
            db.execute("UPDATE orders SET email_sent_at=? WHERE id=? AND email_sent_at IS NULL",
                       (datetime.now(timezone.utc).isoformat(), order_id))
        return True
    return False


def _sync_paid_order_to_sheets(order_id):
    """Deliver a confirmed payment to Sheets once, with safe retry after failure."""
    webhook = current_app.config.get("INTO_SHEETS_WEBHOOK_URL", "").strip()
    token = current_app.config.get("INTO_SHEETS_TOKEN", "").strip()
    if not webhook or not token:
        current_app.logger.error("Paid order %s cannot sync: Google Sheets webhook is not configured", order_id)
        return False

    now = datetime.now(timezone.utc)
    stale_claim = (now - timedelta(minutes=2)).isoformat()
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        order = db.execute("""SELECT o.*,u.full_name AS buyer_name,u.school AS buyer_school,
            u.email AS buyer_email,u.phone AS buyer_phone
            FROM orders o LEFT JOIN users u ON u.id=o.user_id WHERE o.id=?""",
                           (order_id,)).fetchone()
        if not order or order["status"] != "PAID":
            return False
        if order["sheets_synced_at"]:
            return True
        claimed = db.execute("""UPDATE orders SET sheets_claimed_at=?
            WHERE id=? AND status='PAID' AND sheets_synced_at IS NULL
            AND (sheets_claimed_at IS NULL OR sheets_claimed_at < ?)""",
                             (now.isoformat(), order_id, stale_claim)).rowcount == 1
        if not claimed:
            return False
        participants = db.execute("""SELECT full_name,school,email,phone,ticket_code
            FROM order_participants WHERE order_id=? ORDER BY id""", (order_id,)).fetchall()
        payload = {
            "type": "paid_order",
            "token": token,
            "status": "PAID",
            "order": {
                "id": order["id"],
                "package": order["package"],
                "amount": order["amount"],
                "discount_amount": order["discount_amount"],
                "voucher_code": order["voucher_code"] or "",
                "paid_at": order["paid_at"] or now.isoformat(),
                "buyer_name": order["buyer_name"],
                "buyer_school": order["buyer_school"],
                "buyer_email": order["buyer_email"],
                "buyer_phone": order["buyer_phone"],
            },
            "participants": [dict(person) for person in participants],
        }

    synced = False
    try:
        response = requests.post(webhook, json=payload, timeout=20, allow_redirects=True)
        result = response.json()
        synced = bool(response.ok and isinstance(result, dict) and result.get("ok"))
        if not synced:
            current_app.logger.error("Google Sheets rejected paid order %s (HTTP %s): %s",
                                     order_id, response.status_code,
                                     str(result.get("message", "respons tidak berhasil"))[:240]
                                     if isinstance(result, dict) else "respons bukan object JSON")
    except (requests.RequestException, ValueError):
        current_app.logger.exception("Google Sheets delivery failed for paid order %s", order_id)
    with _db() as db:
        if synced:
            db.execute("UPDATE orders SET sheets_synced_at=?,sheets_claimed_at=NULL WHERE id=? AND status='PAID'",
                       (datetime.now(timezone.utc).isoformat(), order_id))
        else:
            db.execute("UPDATE orders SET sheets_claimed_at=NULL WHERE id=? AND sheets_synced_at IS NULL",
                       (order_id,))
    return synced


@store.post("/api/qris/notification")
def qris_notification():
    configured_token = current_app.config.get("QRIS_DEVICE_TOKEN", "").strip()
    supplied_token = request.headers.get("X-Device-Token", "")
    if not configured_token:
        return jsonify(message="Webhook QRIS belum dikonfigurasi."), 503
    if not supplied_token or not hmac.compare_digest(configured_token, supplied_token):
        return jsonify(message="Token perangkat tidak valid."), 401

    body = _json_object()
    event_id = str(body.get("event_id", "")).strip()
    raw_amount = body.get("amount")
    if not event_id or len(event_id) > 160:
        return jsonify(message="event_id wajib diisi (maksimum 160 karakter)."), 400
    if isinstance(raw_amount, bool):
        return jsonify(message="amount harus berupa bilangan rupiah bulat."), 400
    try:
        amount_text = str(raw_amount).strip()
        if not amount_text.isdigit():
            raise ValueError
        amount = int(amount_text)
        if amount <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify(message="amount harus berupa bilangan rupiah bulat positif."), 400

    now = datetime.now(timezone.utc).isoformat()
    order_id = None
    was_duplicate = False
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute(
            "SELECT status,order_id FROM qris_notification_events WHERE event_id=?", (event_id,)
        ).fetchone()
        if previous:
            was_duplicate = True
            order_id = previous["order_id"] if previous["status"] == "MATCHED" else None
        else:
            db.execute(
                "UPDATE orders SET status='EXPIRED' WHERE status IN ('PENDING','PARTIAL') "
                "AND qris_expires_at IS NOT NULL AND qris_expires_at<=?",
                (now,),
            )
            orders = db.execute(
                "SELECT id FROM orders WHERE status='PENDING' AND qris_amount=? "
                "AND qris_expires_at>? ORDER BY created_at ASC,id ASC",
                (amount, now),
            ).fetchall()
            active_orders = db.execute(
                "SELECT COUNT(*) FROM orders WHERE status IN ('PENDING','PARTIAL') "
                "AND qris_expires_at>?",
                (now,),
            ).fetchone()[0]
            same_second = db.execute(
                "SELECT 1 FROM qris_notification_events WHERE status='UNMATCHED' AND amount=? "
                "AND substr(received_at,1,19)=substr(?,1,19) LIMIT 1",
                (amount, now),
            ).fetchone()
            if len(orders) == 1 and active_orders == 1 and not same_second:
                order_id = orders[0]["id"]
                db.execute(
                    "UPDATE orders SET status='PAID',paid_at=COALESCE(paid_at,?) "
                    "WHERE id=? AND status='PENDING'",
                    (now, order_id),
                )
                db.execute(
                    "INSERT INTO qris_notification_events(event_id,amount,received_at,status,order_id) "
                    "VALUES(?,?,?,'MATCHED',?)",
                    (event_id, amount, now, order_id),
                )
            else:
                db.execute(
                    "INSERT INTO qris_notification_events(event_id,amount,received_at,status,reason) "
                    "VALUES(?,?,?,'UNMATCHED',?)",
                    (
                        event_id,
                        amount,
                        now,
                        "AMBIGUOUS_PAYMENT" if len(orders) > 1 or active_orders > 1 or same_second
                        else "PAYMENT_NEEDS_BUYER_CONFIRMATION" if active_orders
                        else "NO_ELIGIBLE_PENDING_ORDER",
                    ),
                )

    if was_duplicate:
        return jsonify(
            ok=False,
            status="DUPLICATE_EVENT",
            order_id=order_id,
            message="event_id ini sudah pernah diterima. Buat event_id baru untuk notifikasi pembayaran ini.",
        ), 409

    if not order_id:
        return jsonify(
            ok=True,
            status="UNMATCHED",
            message="Pembayaran tercatat dan menunggu dicocokkan melalui halaman pesanan.",
        ), 202

    # These operations are idempotent and are also retried by the owner's order-status request.
    tickets_sent = _create_tickets_and_email(order_id)
    sheets_synced = _sync_paid_order_to_sheets(order_id)
    return jsonify(
        ok=True,
        status="PAID",
        order_id=order_id,
        duplicate=was_duplicate,
        email_processed=bool(tickets_sent),
        sheets_synced=bool(sheets_synced),
    ), 200


@store.post("/api/orders/<order_id>/claim-payment")
@login_required
@csrf_required
def claim_order_payment(order_id):
    data = _json_object()
    try:
        event_pk = int(data.get("event_id"))
    except (TypeError, ValueError):
        return jsonify(message="Notifikasi pembayaran tidak valid."), 400
    if event_pk <= 0:
        return jsonify(message="Notifikasi pembayaran tidak valid."), 400

    now = datetime.now(timezone.utc)
    now_text = now.isoformat()
    email_sent = sheets_synced = False
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "UPDATE orders SET status='EXPIRED' WHERE id=? AND status IN ('PENDING','PARTIAL') "
            "AND qris_expires_at IS NOT NULL AND qris_expires_at<=?",
            (order_id, now_text),
        )
        order = db.execute(
            "SELECT id,user_id,amount,status,created_at,qris_expires_at FROM orders WHERE id=?",
            (order_id,),
        ).fetchone()
        if not order or order["user_id"] != session["user_id"]:
            return jsonify(message="Pesanan ini tidak ditemukan."), 404
        if order["status"] not in {"PENDING", "PARTIAL"}:
            return jsonify(message="Pesanan ini tidak lagi menunggu pembayaran."), 409
        event = db.execute(
            "SELECT id,amount,received_at FROM qris_notification_events "
            "WHERE id=? AND status='UNMATCHED'",
            (event_pk,),
        ).fetchone()
        if not event:
            return jsonify(message="Notifikasi ini sudah dipakai atau sedang diperiksa panitia."), 409
        if event["received_at"] < order["created_at"] or event["received_at"] > order["qris_expires_at"]:
            return jsonify(message="Waktu notifikasi berada di luar masa pembayaran pesanan ini."), 409

        duplicate_time = db.execute(
            "SELECT COUNT(*) FROM qris_notification_events WHERE status='UNMATCHED' AND amount=? "
            "AND substr(received_at,1,19)=substr(?,1,19)",
            (event["amount"], event["received_at"]),
        ).fetchone()[0]
        if duplicate_time > 1:
            return jsonify(
                message=(
                    "Ada beberapa notifikasi dengan nominal dan waktu yang sama. "
                    "Hubungi panitia dan kirim bukti pembayaran agar tidak tertaut ke pesanan yang salah."
                ),
            ), 409

        received_before = db.execute(
            "SELECT COALESCE(SUM(amount),0) FROM qris_notification_events "
            "WHERE status='MATCHED' AND order_id=?",
            (order_id,),
        ).fetchone()[0]
        received_total = received_before + event["amount"]
        remaining = max(0, order["amount"] - received_total)
        overpayment = max(0, received_total - order["amount"])
        db.execute(
            "UPDATE qris_notification_events SET status='MATCHED',order_id=?,reason='BUYER_CONFIRMED' "
            "WHERE id=? AND status='UNMATCHED'",
            (order_id, event_pk),
        )
        if remaining:
            next_expiry = (now + timedelta(minutes=10)).isoformat()
            db.execute(
                "UPDATE orders SET status='PARTIAL',qris_amount=?,qris_expires_at=? WHERE id=?",
                (remaining, next_expiry, order_id),
            )
        else:
            db.execute(
                "UPDATE orders SET status='PAID',paid_at=COALESCE(paid_at,?) WHERE id=?",
                (now_text, order_id),
            )
    if not remaining:
        email_sent = _create_tickets_and_email(order_id)
        sheets_synced = _sync_paid_order_to_sheets(order_id)
    if remaining:
        message_text = (
            f"Pembayaran diterima {format_rupiah(received_total)}. Namun jumlah uang ini belum cukup, "
            f"tambahkan {format_rupiah(remaining)} untuk melunasi pesanan."
        )
        qris_image = ""
        if current_app.config.get("QRIS_MODE", "dynamic").strip().lower() == "dynamic":
            try:
                payload = validate_static_payload(current_app.config.get("QRIS_STATIC_PAYLOAD", "").strip())
                qris_image = qr_data_uri(build_dynamic_payload(payload, remaining))
            except QRISError as exc:
                current_app.logger.error("QRIS sisa pembayaran tidak dapat dibuat: %s", exc)
        return jsonify(
            ok=True,
            status="PARTIAL",
            order_id=order_id,
            received_amount=received_total,
            remaining_amount=remaining,
            message=message_text,
            qris_image=qris_image,
            qris_mode=current_app.config.get("QRIS_MODE", "dynamic").strip().lower(),
            qris_expires_at=next_expiry,
        ), 200
    return jsonify(
        ok=True,
        status="PAID",
        order_id=order_id,
        received_amount=received_total,
        overpayment_amount=overpayment,
        email_processed=bool(email_sent),
        sheets_synced=bool(sheets_synced),
    ), 200


def format_rupiah(amount):
    return "Rp{:,.0f}".format(int(amount)).replace(",", ".")


@store.get("/api/orders/<order_id>")
@store.get("/api/orders/<order_id>/status")
@login_required
def order_status(order_id):
    now = datetime.now(timezone.utc).isoformat()
    with _db() as db:
        db.execute(
            "UPDATE orders SET status='EXPIRED' WHERE id=? AND status IN ('PENDING','PARTIAL') "
            "AND qris_expires_at IS NOT NULL AND qris_expires_at<=?",
            (order_id, now),
        )
        order = db.execute(
            "SELECT id,package,amount,discount_amount,status,created_at,paid_at,"
            "email_sent_at,sheets_synced_at,user_id,qris_expires_at FROM orders WHERE id=?",
            (order_id,),
        ).fetchone()
        if not order or order["user_id"] != session["user_id"]:
            return jsonify(message="Pesanan ini tidak ditemukan. Coba muat ulang halaman."), 404
        paid = order["status"] == "PAID"
    if paid:
        _create_tickets_and_email(order_id)
        _sync_paid_order_to_sheets(order_id)
    with _db() as db:
        order = db.execute(
            "SELECT id,package,amount,discount_amount,status,created_at,paid_at,"
            "email_sent_at,sheets_synced_at,qris_expires_at FROM orders WHERE id=?",
            (order_id,),
        ).fetchone()
        received_amount = db.execute(
            "SELECT COALESCE(SUM(amount),0) FROM qris_notification_events "
            "WHERE status='MATCHED' AND order_id=?",
            (order_id,),
        ).fetchone()[0]
        payment_events = db.execute(
            "SELECT e.id,e.amount,e.received_at, "
            "(SELECT COUNT(*) FROM qris_notification_events x WHERE x.status='UNMATCHED' "
            "AND x.amount=e.amount AND substr(x.received_at,1,19)=substr(e.received_at,1,19)) AS similar_count "
            "FROM qris_notification_events e WHERE e.status='UNMATCHED' "
            "AND e.received_at>=? AND e.received_at<=? "
            "ORDER BY e.received_at DESC LIMIT 30",
            (order["created_at"], order["qris_expires_at"] or now),
        ).fetchall()
    return jsonify(
        order={
            key: order[key]
            for key in (
                "id",
                "package",
                "amount",
                "discount_amount",
                "status",
                "created_at",
                "paid_at",
                "qris_expires_at",
            )
        },
        payment={
            "received_amount": received_amount,
            "remaining_amount": max(0, order["amount"] - received_amount),
            "overpayment_amount": max(0, received_amount - order["amount"]),
            "events": [
                {
                    "id": event["id"],
                    "amount": event["amount"],
                    "received_at": event["received_at"],
                    "ambiguous": event["similar_count"] > 1,
                }
                for event in payment_events
            ],
        },
        email_sent=bool(order["email_sent_at"]),
        sheets_synced=bool(order["sheets_synced_at"]),
    )
