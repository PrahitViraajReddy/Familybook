import streamlit as st
import streamlit.components.v1 as components
import psycopg2
from psycopg2.extras import RealDictCursor
import bcrypt
import re
import random
import string
from datetime import datetime, date, timedelta
import base64
from PIL import Image
import io
import json
import html as _html

def _esc(s):
    return _html.escape(str(s or ""))


# ── Page config ─────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="VanshaVriksha — Family Tree",
    page_icon="🌳",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# ── PostgreSQL connection pool ───────────────────────────────────────────────
# Credentials: keep in .streamlit/secrets.toml in production.
# On Render: set POSTGRES_URI as an environment variable.
import psycopg2.pool as _pg_pool
from contextlib import contextmanager
import os

# Try st.secrets first (local / Streamlit Cloud), fallback to env var (Render)
# Prefer Render's environment variable; st.secrets may raise when no secrets.toml exists.
POSTGRES_URI = os.environ.get("POSTGRES_URI")
if not POSTGRES_URI:
    try:
        POSTGRES_URI = st.secrets.get("POSTGRES_URI")
    except (FileNotFoundError, KeyError):
        POSTGRES_URI = None

if not POSTGRES_URI:
    st.error("❌ POSTGRES_URI not set. Add it to .streamlit/secrets.toml or as an environment variable.")
    st.stop()

# ── TCP keepalives stop Supabase from silently killing idle connections ───────
# keepalives=1          → enable TCP keepalive probes
# keepalives_idle=30    → send first probe after 30 s of silence
# keepalives_interval=5 → re-probe every 5 s
# keepalives_count=3    → drop connection after 3 failed probes
# sslmode=require       → required by Supabase connection pooler
_KEEPALIVE_KWARGS = dict(
    keepalives=1,
    keepalives_idle=30,
    keepalives_interval=5,
    keepalives_count=3,
    connect_timeout=10,
    sslmode="require",
)

def _new_connection():
    """Open a single fresh connection with keepalives enabled."""
    return psycopg2.connect(
        POSTGRES_URI,
        cursor_factory=RealDictCursor,
        **_KEEPALIVE_KWARGS,
    )

@st.cache_resource
def _get_pool():
    """
    One ThreadedConnectionPool shared across all Streamlit reruns.
    minconn=2  → always keep 2 warm connections ready
    maxconn=10 → never exceed 10 (Supabase free tier limit is ~50)
    """
    return _pg_pool.ThreadedConnectionPool(
        minconn=2,
        maxconn=10,
        dsn=POSTGRES_URI,
        cursor_factory=RealDictCursor,
        **_KEEPALIVE_KWARGS,
    )

@contextmanager
def _get_conn():
    """
    Borrow a connection from the pool.
    - Runs a cheap liveness ping; if the connection is dead (Supabase killed it
      after idle timeout), discards it and opens a fresh one.
    - Always returns the connection to the pool on exit.
    """
    pool = _get_pool()
    conn = pool.getconn()
    try:
        # Liveness check — catches connections killed by Supabase idle timeout
        try:
            with conn.cursor() as _cur:
                _cur.execute("SELECT 1")
        except Exception:
            # Connection is dead — discard it and borrow a replacement
            # from the same pool. A standalone connection must NOT be passed
            # to pool.putconn(), because ThreadedConnectionPool only tracks
            # connections it created itself.
            pool.putconn(conn, close=True)
            conn = pool.getconn()
            with conn.cursor() as _cur:
                _cur.execute("SELECT 1")
        yield conn
    except Exception:
        # Return broken connection so the pool can discard it
        try:
            pool.putconn(conn, close=True)
        except Exception:
            pass
        raise
    else:
        pool.putconn(conn)


def _init_db():
    """Create all tables and indexes once on first boot."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id            SERIAL PRIMARY KEY,
                full_name     TEXT        NOT NULL,
                email         TEXT        NOT NULL UNIQUE,
                password      TEXT        NOT NULL,
                dob           DATE        NOT NULL,
                dynasty_name  TEXT        NOT NULL,
                gender        TEXT        DEFAULT '',
                birth_city    TEXT        DEFAULT '',
                current_city  TEXT        DEFAULT '',
                occupation    TEXT        DEFAULT '',
                religion      TEXT        DEFAULT '',
                caste         TEXT        DEFAULT '',
                gotram        TEXT        DEFAULT '',
                profile_photo TEXT        DEFAULT '',
                bio           TEXT        DEFAULT '',
                privacy_dob   BOOLEAN     DEFAULT TRUE,
                privacy_email BOOLEAN     DEFAULT FALSE,
                privacy_city  BOOLEAN     DEFAULT TRUE,
                privacy_occ   BOOLEAN     DEFAULT TRUE,
                verified      BOOLEAN     DEFAULT FALSE,
                created_at    TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS family_links (
                id          SERIAL PRIMARY KEY,
                user_id     INTEGER     NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                member_id   INTEGER     REFERENCES users(id) ON DELETE SET NULL,
                member_name TEXT        NOT NULL,
                relation    TEXT        NOT NULL,
                created_at  TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS otp_store (
                email       TEXT PRIMARY KEY,
                otp         TEXT        NOT NULL,
                expires_at  TIMESTAMPTZ NOT NULL
            );

            CREATE TABLE IF NOT EXISTS family_albums (
                id           SERIAL PRIMARY KEY,
                user_id      INTEGER     NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                dynasty_name TEXT        NOT NULL,
                title        TEXT        NOT NULL,
                description  TEXT        DEFAULT '',
                cover_photo  TEXT        DEFAULT '',
                privacy      TEXT        DEFAULT 'dynasty',
                created_at   TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS album_media (
                id          SERIAL PRIMARY KEY,
                album_id    INTEGER     NOT NULL REFERENCES family_albums(id) ON DELETE CASCADE,
                user_id     INTEGER     NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                media_type  TEXT        NOT NULL DEFAULT 'photo',
                media_data  TEXT        NOT NULL,
                caption     TEXT        DEFAULT '',
                location    TEXT        DEFAULT '',
                tags        TEXT        DEFAULT '',
                taken_on    DATE,
                created_at  TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS media_reactions (
                id          SERIAL PRIMARY KEY,
                media_id    INTEGER     NOT NULL REFERENCES album_media(id) ON DELETE CASCADE,
                user_id     INTEGER     NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                reaction    TEXT        NOT NULL,
                UNIQUE(media_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS media_comments (
                id          SERIAL PRIMARY KEY,
                media_id    INTEGER     NOT NULL REFERENCES album_media(id) ON DELETE CASCADE,
                user_id     INTEGER     NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                comment     TEXT        NOT NULL,
                created_at  TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS family_diary (
                id          SERIAL PRIMARY KEY,
                user_id     INTEGER     NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                title       TEXT        NOT NULL,
                content     TEXT        NOT NULL,
                tags        TEXT        DEFAULT '',
                mood        TEXT        DEFAULT '',
                privacy     TEXT        DEFAULT 'private',
                is_draft    BOOLEAN     DEFAULT FALSE,
                entry_date  DATE        NOT NULL,
                created_at  TIMESTAMPTZ DEFAULT NOW(),
                updated_at  TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS family_timeline (
                id           SERIAL PRIMARY KEY,
                user_id      INTEGER     NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                dynasty_name TEXT        NOT NULL,
                event_type   TEXT        NOT NULL,
                title        TEXT        NOT NULL,
                description  TEXT        DEFAULT '',
                event_date   DATE        NOT NULL,
                location     TEXT        DEFAULT '',
                tags         TEXT        DEFAULT '',
                media_data   TEXT        DEFAULT '',
                privacy      TEXT        DEFAULT 'dynasty',
                created_at   TIMESTAMPTZ DEFAULT NOW()
            );

            ALTER TABLE users ADD COLUMN IF NOT EXISTS bio TEXT DEFAULT '';
            ALTER TABLE users ADD COLUMN IF NOT EXISTS privacy_dob BOOLEAN DEFAULT TRUE;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS privacy_email BOOLEAN DEFAULT FALSE;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS religion TEXT DEFAULT '';
            ALTER TABLE users ADD COLUMN IF NOT EXISTS caste TEXT DEFAULT '';
            ALTER TABLE users ADD COLUMN IF NOT EXISTS gotram TEXT DEFAULT '';
            ALTER TABLE users ADD COLUMN IF NOT EXISTS privacy_city BOOLEAN DEFAULT TRUE;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS privacy_occ BOOLEAN DEFAULT TRUE;

            CREATE INDEX IF NOT EXISTS idx_users_dynasty
            ON users(dynasty_name);

            CREATE INDEX IF NOT EXISTS idx_links_user
            ON family_links(user_id);

            CREATE INDEX IF NOT EXISTS idx_albums_dynasty
            ON family_albums(dynasty_name);

            CREATE INDEX IF NOT EXISTS idx_media_album
            ON album_media(album_id);

            CREATE INDEX IF NOT EXISTS idx_diary_user
            ON family_diary(user_id);

            CREATE INDEX IF NOT EXISTS idx_timeline_dynasty
            ON family_timeline(dynasty_name);

            -- Prevent the same registered member from being linked twice under
            -- different relation names. The constraint is partial (WHERE member_id
            -- IS NOT NULL) so unregistered name-only entries are unaffected.
            DO $$ BEGIN
              IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'uq_family_links_user_member'
              ) THEN
                ALTER TABLE family_links
                  ADD CONSTRAINT uq_family_links_user_member
                  UNIQUE (user_id, member_id);
              END IF;
            END $$;
            """)
        conn.commit()


try:
    _init_db()
    _db_error = None
except Exception as e:
    _db_error = str(e)


def _migrate_relation_aliases():
    """
    One-time data migration: rewrite any stored variant/alias relation names
    in family_links to their canonical form.
    E.g.  "Brother-in-law (Jija)" → "Brother-in-law"
    Safe to run on every boot — only updates rows that need it.
    """
    try:
        rows = q_all("SELECT id, relation FROM family_links")
        for row in rows:
            canonical = normalize_relation(row["relation"])
            if canonical != row["relation"]:
                q_exec(
                    "UPDATE family_links SET relation=%s WHERE id=%s",
                    (canonical, row["id"])
                )
    except Exception:
        pass   # non-fatal — tree normalization still handles display


def db_ok():
    """Quick liveness check — borrows and immediately returns a connection."""
    try:
        with _get_conn():
            return True
    except Exception:
        return False


# ── Helpers ──────────────────────────────────────────────────────────────────

def hash_pw(p):
    return bcrypt.hashpw(p.encode(), bcrypt.gensalt()).decode()


def check_pw(p, h):
    return bcrypt.checkpw(p.encode(), h.encode())


def gen_otp():
    return "".join(random.choices(string.digits, k=6))


def valid_email(e):
    return bool(re.match(r"[^@]+@[^@]+\.[^@]+", e))


def calc_age(dob):
    t = date.today()
    return t.year - dob.year - ((t.month, t.day) < (dob.month, dob.day))


def q_one(sql, params=()):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()


def q_all(sql, params=()):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def q_exec(sql, params=()):
    with _get_conn() as conn:
        try:
            with conn.cursor() as cur:
                cur.execute(sql, params)
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def q_exec_return(sql, params=()):
    with _get_conn() as conn:
        try:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                row = cur.fetchone()
            conn.commit()
            return row
        except Exception:
            conn.rollback()
            raise


@st.cache_data(ttl=30, show_spinner=False)
def get_user(uid):
    return q_one(
        "SELECT * FROM users WHERE id=%s",
        (uid,)
    )


@st.cache_data(ttl=30, show_spinner=False)
def get_user_email(email):
    return q_one(
        "SELECT * FROM users WHERE email=%s",
        (email.lower().strip(),)
    )


def get_links(uid):
    return q_all("""
        SELECT fl.*, 
               u.full_name as linked_name,
               u.dynasty_name as linked_dynasty,
               u.profile_photo as linked_photo,
               u.dob as linked_dob,
               u.gender as linked_gender,
               u.current_city as linked_city,
               u.occupation as linked_occ
        FROM family_links fl
        LEFT JOIN users u ON u.id = fl.member_id
        WHERE fl.user_id = %s
        ORDER BY fl.relation, fl.member_name
    """, (uid,))

# ── Relations ────────────────────────────────────────────────────────────────
RELATION_GROUPS = {
    "👨‍👩‍👦 Parents":         ["Father","Mother","Stepfather","Stepmother"],
    "👫 Siblings":            ["Brother","Sister","Stepbrother","Stepsister"],
    "💍 Spouse / Partner":    ["Husband","Wife","Partner"],
    "👶 Children":            ["Son","Daughter","Stepson","Stepdaughter"],
    "👴 Grandparents":        ["Paternal Grandfather","Paternal Grandmother",
                               "Maternal Grandfather","Maternal Grandmother"],
    "🧒 Grandchildren":       ["Grandson","Granddaughter"],
    "🫂 Aunts & Uncles":      ["Paternal Uncle","Elder Paternal Uncle",
                               "Paternal Aunt","Maternal Uncle","Maternal Aunt",
                               "Maternal Uncle's Wife","Paternal Aunt's Husband"],
    "🏠 In-laws":             ["Father-in-law","Mother-in-law",
                               "Brother-in-law","Husband's Brother","Wife's Sister's Husband",
                               "Husband's Sister","Brother's Wife","Wife's Sister",
                               "Son-in-law","Daughter-in-law",
                               "Sister's Father-in-law","Sister's Mother-in-law",
                               "Brother's Father-in-law","Brother's Mother-in-law"],
    "🧑‍🤝‍🧑 Cousins":          ["Cousin (Male)","Cousin (Female)","First Cousin","Second Cousin"],
    "👦 Nephews & Nieces":    ["Nephew","Niece",
                               "Nephew's Wife","Niece's Husband",
                               "Grand Nephew","Grand Niece"],
    "🧓 Great-grandparents":  ["Great-grandfather","Great-grandmother",
                               "Paternal Great-grandfather","Paternal Great-grandmother",
                               "Maternal Great-grandfather","Maternal Great-grandmother"],
    "👼 Great-grandchildren": ["Great-grandson","Great-granddaughter"],
    "🌐 Others":              ["Family Friend","Guardian","Ward","Other"],
}

ALL_RELATIONS = [r for rels in RELATION_GROUPS.values() for r in rels]

# ── Relation Alias Normalization ──────────────────────────────────────────────
# Maps non-standard / regional variant names → canonical relation strings.
# This handles data entered before strict validation, regional nicknames, etc.
RELATION_ALIASES: dict[str, str] = {
    # Brother-in-law variants (Jija = Hindi/Telugu for sister's husband)
    "brother-in-law (jija)":        "Brother-in-law",
    "jija":                         "Brother-in-law",
    "jijaji":                       "Brother-in-law",
    "sala":                         "Brother-in-law",
    "saala":                        "Brother-in-law",
    # Sister-in-law variants
    "sister-in-law (bhabhi)":       "Husband's Sister",
    "bhabhi":                       "Brother's Wife",
    "bhabi":                        "Brother's Wife",
    "nanad":                        "Husband's Sister",
    # Father variants
    "nanna":                        "Father",
    "nana":                         "Father",
    "daddy":                        "Father",
    "dad":                          "Father",
    "appa":                         "Father",
    # Mother variants
    "amma":                         "Mother",
    "mom":                          "Mother",
    "mummy":                        "Mother",
    "maa":                          "Mother",
    # Grandfather / Grandmother variants
    "thatha":                       "Paternal Grandfather",
    "tata":                         "Paternal Grandfather",
    "avva":                         "Paternal Grandmother",
    "ajji":                         "Paternal Grandmother",
    "nanna tata":                   "Paternal Grandfather",
    "ammamma":                      "Maternal Grandmother",
    "amma nanna":                   "Maternal Grandfather",
    # Great-grandparent variants
    "great grandmother":            "Great-grandmother",
    "great grandfather":            "Great-grandfather",
    "peddamma":                     "Paternal Aunt",
    "pedananna":                    "Paternal Uncle",
    # Spouse variants
    "hubby":                        "Husband",
    "wife (spouse)":                "Wife",
    "husband (spouse)":             "Husband",
    # Niece/Nephew variants
    "bhatija":                      "Nephew",
    "bhanji":                       "Niece",
}

RELATION_GEN = {
    "Great-grandfather": -3, "Great-grandmother": -3,
    "Paternal Grandfather": -2, "Paternal Grandmother": -2,
    "Maternal Grandfather": -2, "Maternal Grandmother": -2,
    "Father": -1, "Mother": -1, "Stepfather": -1, "Stepmother": -1,
    "Father-in-law": -1, "Mother-in-law": -1,
    "Paternal Uncle": -1, "Elder Paternal Uncle": -1,
    "Paternal Aunt": -1,
    "Maternal Uncle": -1, "Maternal Aunt": -1,
    "Brother": 0, "Sister": 0, "Stepbrother": 0, "Stepsister": 0,
    "Husband": 0, "Wife": 0, "Partner": 0,
    "Cousin (Male)": 0, "Cousin (Female)": 0,
    "First Cousin": 0, "Second Cousin": 0,
    "Brother-in-law": 0, "Husband's Brother": 0,
    "Wife's Sister's Husband": 0,
    "Husband's Sister": 0, "Brother's Wife": 0, "Wife's Sister": 0,
    "Son": 1, "Daughter": 1, "Stepson": 1, "Stepdaughter": 1,
    "Nephew": 1, "Niece": 1,
    "Son-in-law": 1, "Daughter-in-law": 1,
    "Grandson": 2, "Granddaughter": 2,
    "Great-grandson": 3, "Great-granddaughter": 3,
    "Family Friend": 0, "Guardian": -1, "Ward": 1, "Other": 0,
    # Extended in-laws (gen -1 — parents row, sister/brother side)
    "Sister's Father-in-law": -1, "Sister's Mother-in-law": -1,
    "Brother's Father-in-law": -1, "Brother's Mother-in-law": -1,
    # Aunts & Uncles extended
    "Maternal Uncle's Wife": -1, "Paternal Uncle's Wife": -1, "Paternal Aunt's Husband": -1,
    # Nephews & Nieces extended
    "Nephew's Wife": 1, "Niece's Husband": 1,
    "Grand Nephew": 2, "Grand Niece": 2,
    # Great-grandparents extended
    "Paternal Great-grandfather": -3, "Paternal Great-grandmother": -3,
    "Maternal Great-grandfather": -3, "Maternal Great-grandmother": -3,
}

GEN_COLORS = {
    -3: "#7C3AED", -2: "#4F46E5", -1: "#2563EB",
     0: "#C9A84C",
     1: "#059669",  2: "#D97706",  3: "#DC2626",
}


def normalize_relation(rel: str) -> str:
    """
    Return the canonical relation string for a given input.
    Handles variants like "Brother-in-law (Jija)" -> "Brother-in-law".
    Steps: exact match -> alias map -> prefix match -> original.
    """
    if not rel:
        return rel
    rel_stripped = rel.strip()
    if rel_stripped in RELATION_GEN:
        return rel_stripped
    lower = rel_stripped.lower()
    if lower in RELATION_ALIASES:
        return RELATION_ALIASES[lower]
    # Prefix match catches "(Jija)", "(Bhabhi)" etc. appended to canonical
    for canonical in sorted(RELATION_GEN, key=len, reverse=True):
        if lower.startswith(canonical.lower()):
            return canonical
    return rel_stripped


# Run alias migration now that all maps are defined
try:
    _migrate_relation_aliases()
except Exception:
    pass

MOODS = ["😊 Happy", "😢 Sad", "🥹 Nostalgic", "🎉 Celebratory", "😌 Peaceful", "😤 Frustrated", "🥰 Grateful", "😮 Surprised"]
EVENT_TYPES = ["🎂 Birth", "💍 Marriage", "⚰️ Death", "🏠 Migration", "🎓 Education", "💼 Career", "🏆 Achievement", "🌏 Travel", "🙏 Religious", "👨‍👩‍👧 Family Reunion", "📅 Other"]

# ── Inverse Relation Map (PATCH: Bidirectional Links) ────────────────────────
INVERSE_RELATION = {
    # Parents ↔ Children  (gender refined by get_inverse_relation)
    "Father":           "Son",
    "Mother":           "Son",
    "Stepfather":       "Stepson",
    "Stepmother":       "Stepson",
    # Siblings ↔ Siblings  (gender-refined by get_inverse_relation)
    "Brother":          "Brother",   # refined to "Sister" if target is female
    "Sister":           "Sister",    # refined to "Brother" if target is male
    "Stepbrother":      "Stepbrother",
    "Stepsister":       "Stepsister",
    # Spouse ↔ Spouse
    "Husband":          "Wife",
    "Wife":             "Husband",
    "Partner":          "Partner",
    # Children ↔ Parents
    "Son":              "Father",
    "Daughter":         "Father",
    "Stepson":          "Stepfather",
    "Stepdaughter":     "Stepfather",
    # Grandparents ↔ Grandchildren
    "Paternal Grandfather": "Grandson",
    "Paternal Grandmother": "Grandson",
    "Maternal Grandfather": "Grandson",
    "Maternal Grandmother": "Grandson",
    "Grandson":         "Paternal Grandfather",
    "Granddaughter":    "Paternal Grandfather",
    # Great-grandparents ↔ Great-grandchildren
    "Great-grandfather":   "Great-grandson",
    "Great-grandmother":   "Great-grandson",
    "Great-grandson":      "Great-grandfather",
    "Great-granddaughter": "Great-grandfather",
    # Aunts & Uncles ↔ Nephews & Nieces
    "Paternal Uncle": "Nephew",
    "Elder Paternal Uncle":    "Nephew",
    "Paternal Aunt":     "Nephew",
    "Maternal Uncle":   "Nephew",
    "Maternal Aunt":   "Nephew",
    "Nephew":           "Paternal Uncle",
    "Niece":            "Paternal Uncle",
    # In-laws
    "Father-in-law":    "Son-in-law",
    "Mother-in-law":    "Son-in-law",
    "Son-in-law":       "Father-in-law",
    "Daughter-in-law":  "Father-in-law",
    "Brother-in-law":            "Husband's Sister",
    "Husband's Brother":           "Brother's Wife",
    "Wife's Sister's Husband": "Husband's Sister",
    "Husband's Sister":            "Brother-in-law",
    "Brother's Wife":           "Husband's Brother",
    "Wife's Sister":             "Brother-in-law",
    # Cousins ↔ Cousins
    "Cousin (Male)":    "Cousin (Male)",
    "Cousin (Female)":  "Cousin (Female)",
    "First Cousin":     "First Cousin",
    "Second Cousin":    "Second Cousin",
    # Others
    "Family Friend":    "Family Friend",
    "Guardian":         "Ward",
    "Ward":             "Guardian",
    "Other":            "Other",
    # Extended in-laws
    "Sister's Father-in-law":  "Son-in-law",
    "Sister's Mother-in-law":  "Son-in-law",
    "Brother's Father-in-law": "Son-in-law",
    "Brother's Mother-in-law": "Son-in-law",
    # Aunts & Uncles extended
    "Maternal Uncle's Wife":    "Maternal Uncle",
    "Paternal Uncle's Wife": "Paternal Uncle",
    "Paternal Aunt's Husband": "Paternal Aunt",
    # Nephews & Nieces extended
    "Nephew's Wife":   "Paternal Uncle",
    "Niece's Husband": "Paternal Uncle",
    "Grand Nephew":     "Paternal Grandfather",
    "Grand Niece":      "Paternal Grandfather",
    # Great-grandparents extended
    "Paternal Great-grandfather": "Great-grandson",
    "Paternal Great-grandmother": "Great-grandson",
    "Maternal Great-grandfather": "Great-grandson",
    "Maternal Great-grandmother": "Great-grandson",
}


def get_inverse_relation(relation: str, target_gender: str = "") -> str:
    """
    Return the correct inverse relation label.
    Uses gender of target user to refine generic inverses like Son/Daughter.
    """
    inv = INVERSE_RELATION.get(relation, "Other")
    gender = (target_gender or "").lower()

    GENDER_REFINE = {
        "Stepbrother": {"female": "Stepsister", "f": "Stepsister"},
        "Stepsister": {"male": "Stepbrother", "m": "Stepbrother"},
        "Son":              {"female": "Daughter",        "f": "Daughter"},
        "Stepson":          {"female": "Stepdaughter",    "f": "Stepdaughter"},
        "Grandson":         {"female": "Granddaughter",   "f": "Granddaughter"},
        "Great-grandson":   {"female": "Great-granddaughter", "f": "Great-granddaughter"},
        "Nephew":           {"female": "Niece",           "f": "Niece"},
        "Son-in-law":       {"female": "Daughter-in-law", "f": "Daughter-in-law"},
        "Father":           {"female": "Mother",          "f": "Mother"},
        "Stepfather":       {"female": "Stepmother",      "f": "Stepmother"},
        "Paternal Grandfather": {"female": "Paternal Grandmother", "f": "Paternal Grandmother"},
        "Maternal Grandfather": {"female": "Maternal Grandmother", "f": "Maternal Grandmother"},
        "Great-grandfather":{"female": "Great-grandmother","f": "Great-grandmother"},
        "Husband":          {"female": "Wife",            "f": "Wife"},
        "Wife":             {"male":   "Husband",         "m": "Husband"},
        "Brother":          {"female": "Sister",          "f": "Sister"},
        "Sister":           {"male":   "Brother",         "m": "Brother"},
        "Cousin (Male)":    {"female": "Cousin (Female)", "f": "Cousin (Female)"},
        "Cousin (Female)":  {"male":   "Cousin (Male)",   "m": "Cousin (Male)"},
    }

    if inv in GENDER_REFINE:
        for key, refined in GENDER_REFINE[inv].items():
            if key == gender.strip():
                return refined

    return inv


# ── Bidirectional link helpers (PATCH) ───────────────────────────────────────
def _insert_link(user_id, member_id, member_name, relation):
    """Insert a family link only if it doesn't already exist."""
    existing = q_one(
        "SELECT id FROM family_links WHERE user_id=%s AND member_id=%s AND relation=%s",
        (user_id, member_id, relation)
    )
    if not existing:
        q_exec(
            "INSERT INTO family_links(user_id, member_id, member_name, relation) "
            "VALUES (%s, %s, %s, %s)",
            (user_id, member_id, member_name, relation)
        )


def _delete_reciprocal(link_id, current_uid):
    """
    When user deletes link_id, also remove the matching reciprocal row from
    the linked user's profile.
    """
    lk = q_one("SELECT * FROM family_links WHERE id=%s", (link_id,))
    if not lk:
        return
    if lk.get("member_id"):
        q_exec(
            "DELETE FROM family_links WHERE user_id=%s AND member_id=%s",
            (lk["member_id"], current_uid)
        )


def _link_button_handler(uid, res, rel_type):
    """
    Creates BOTH directions of the link simultaneously.
    Call this inside the "Link" button block.
    """
    existing = q_one(
        "SELECT id FROM family_links WHERE user_id=%s AND member_id=%s",
        (uid, res["id"])
    )
    if existing:
        set_msg("Already linked.", "error")
        return

    # A → B (what user A chose)
    _insert_link(
        user_id=uid,
        member_id=res["id"],
        member_name=res["full_name"],
        relation=rel_type,
    )

    # B → A (automatic inverse)
    current_user = q_one("SELECT full_name, gender FROM users WHERE id=%s", (uid,))
    inv_relation = get_inverse_relation(rel_type, current_user["gender"] if current_user else "")

    _insert_link(
        user_id=res["id"],
        member_id=uid,
        member_name=current_user["full_name"] if current_user else "Family Member",
        relation=inv_relation,
    )

    set_msg(
        f"Linked! {res['full_name']} added as your {rel_type}. "
        f"You appear as their {inv_relation}. 🔗",
        "success"
    )


def _remove_link_handler(lk, uid, name):
    """Deletes the link AND its reciprocal from the other user's profile."""
    _delete_reciprocal(lk["id"], uid)
    q_exec("DELETE FROM family_links WHERE id=%s AND user_id=%s", (lk["id"], uid))
    set_msg(f"Removed {name} and their reciprocal link. ✓", "info")


def relation_selectbox(label: str, key: str, default: str = "Son") -> str:
    default_group = next(
        (g for g, rels in RELATION_GROUPS.items() if default in rels),
        list(RELATION_GROUPS.keys())[0]
    )
    group_key    = f"{key}_group"
    relation_key = f"{key}_rel"
    group_names  = list(RELATION_GROUPS.keys())

    if group_key not in st.session_state:
        st.session_state[group_key] = default_group

    col_a, col_b = st.columns(2)
    with col_a:
        chosen_group = st.selectbox(
            "Category",
            options=group_names,
            key=group_key,
        )
    rels_in_group = RELATION_GROUPS[chosen_group]
    current_rel   = st.session_state.get(relation_key, default)
    rel_idx       = rels_in_group.index(current_rel) if current_rel in rels_in_group else 0
    with col_b:
        chosen_rel = st.selectbox(
            "Relation",
            options=rels_in_group,
            index=rel_idx,
            key=relation_key,
        )
    return chosen_rel

# ── Photo helpers ─────────────────────────────────────────────────────────────
MAX_PHOTO_KB = 800

def process_photo(uploaded_file, size=150) -> tuple:
    try:
        file_bytes = uploaded_file.read()
        if len(file_bytes) > MAX_PHOTO_KB * 1024:
            return None, f"File too large (max {MAX_PHOTO_KB} KB)."
        img = Image.open(io.BytesIO(file_bytes)).convert("RGB")
        w, h = img.size
        mn = min(w, h)
        img = img.crop(((w-mn)//2, (h-mn)//2, (w-mn)//2+mn, (h-mn)//2+mn))
        img = img.resize((size, size), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=78, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode()
        return f"data:image/jpeg;base64,{b64}", None
    except Exception as e:
        return None, "Could not process image. Please try a different file."

def process_photo_rect(uploaded_file, max_w=800, max_h=600) -> tuple:
    """For album photos — keep aspect ratio, just resize large images."""
    try:
        file_bytes = uploaded_file.read()
        if len(file_bytes) > 4 * 1024 * 1024:
            return None, "File too large (max 4 MB)."
        img = Image.open(io.BytesIO(file_bytes)).convert("RGB")
        img.thumbnail((max_w, max_h), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode()
        return f"data:image/jpeg;base64,{b64}", None
    except Exception as e:
        return None, "Could not process image. Please try a different file."

def avatar_html(photo_data, initials, size=72):
    if photo_data:
        return (
            f'<img src="{photo_data}" '
            f'style="width:{size}px;height:{size}px;border-radius:50%;'
            f'object-fit:cover;border:2.5px solid var(--gold);flex-shrink:0;" />'
        )
    font = max(12, size // 2 - 4)
    return (
        f'<span style="width:{size}px;height:{size}px;border-radius:50%;'
        f'background:linear-gradient(135deg,var(--bark),var(--moss));'
        f'display:inline-flex;align-items:center;justify-content:center;'
        f'font-family:\'Cormorant Garamond\',serif;font-size:{font}px;'
        f'color:var(--gold);flex-shrink:0;border:2.5px solid var(--gold);">'
        f'{initials}</span>'
    )

# ── CSS ────────────────────────────────────────────────────────────────────────
st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=Cormorant+Garamond:ital,wght@0,400;0,600;0,700;1,400&family=DM+Sans:wght@300;400;500;600&display=swap');

:root{
  --cream:#FAF7F2; --parchment:#F0EBE1; --bark:#5C3D2E; --moss:#3B5249;
  --gold:#C9A84C; --rust:#A0522D; --ink:#1C1C1C; --mist:#8C9E8E;
  --shadow:rgba(28,28,28,0.10); --card-bg:#FFFFFF;
}

html,body,[data-testid="stAppViewContainer"]{
  background:var(--cream)!important;
  font-family:'DM Sans',sans-serif!important;
  color:var(--ink)!important;
}
#MainMenu,footer,[data-testid="stToolbar"],[data-testid="stDecoration"],[data-testid="stStatusWidget"]{display:none!important;}
header[data-testid="stHeader"]{background:transparent!important;}
[data-testid="block-container"]{max-width:1060px;margin:0 auto;padding:1.5rem 1.5rem 4rem!important;}

/* Hero */
.hero{background:linear-gradient(135deg,var(--bark) 0%,var(--moss) 100%);border-radius:20px;padding:2.5rem 2rem 2rem;text-align:center;margin-bottom:2rem;position:relative;overflow:hidden;}
.hero::before{content:'';position:absolute;inset:0;background:url("data:image/svg+xml,%3Csvg width='60' height='60' viewBox='0 0 60 60' xmlns='http://www.w3.org/2000/svg'%3E%3Cg fill='none'%3E%3Cg fill='%23ffffff' fill-opacity='0.04'%3E%3Cpath d='M36 34v-4h-2v4h-4v2h4v4h2v-4h4v-2h-4zm0-30V0h-2v4h-4v2h4v4h2V6h4V4h-4zM6 34v-4H4v4H0v2h4v4h2v-4h4v-2H6zM6 4V0H4v4H0v2h4v4h2V6h4V4H6z'/%3E%3C/g%3E%3C/g%3E%3C/svg%3E");}
.hero-title{font-family:'Cormorant Garamond',serif;font-size:2.8rem;font-weight:700;color:var(--gold);letter-spacing:2px;margin:0 0 .3rem;position:relative;}
.hero-sub{font-size:.93rem;color:rgba(255,255,255,.75);letter-spacing:.4px;position:relative;}

/* Cards */
.card{background:var(--card-bg);border-radius:14px;padding:1.8rem;box-shadow:0 2px 18px var(--shadow);border:1px solid var(--parchment);margin-bottom:1.2rem;}
.card-title{font-family:'Cormorant Garamond',serif;font-size:1.45rem;font-weight:600;color:var(--bark);margin-bottom:1rem;padding-bottom:.5rem;border-bottom:2px solid var(--parchment);}

/* Badges */
.badge{display:inline-block;padding:.2rem .65rem;border-radius:20px;font-size:.73rem;font-weight:500;margin:.2rem;}
.badge-gold{background:#FDF3DC;color:var(--rust);border:1px solid var(--gold);}
.badge-green{background:#EAF4EE;color:var(--moss);border:1px solid var(--moss);}
.badge-blue{background:#EAF0FB;color:#1A3A6E;border:1px solid #3B6ECA;}
.badge-purple{background:#F3EEFF;color:#5B21B6;border:1px solid #7C3AED;}
.badge-red{background:#FEF2F2;color:#991B1B;border:1px solid #DC2626;}

/* Messages */
.msg-success{background:#EAF7EE;border-left:4px solid var(--moss);border-radius:8px;padding:.85rem 1rem;margin:.7rem 0;color:#1E4D2B;font-size:.88rem;}
.msg-error  {background:#FDECEA;border-left:4px solid #C0392B;border-radius:8px;padding:.85rem 1rem;margin:.7rem 0;color:#922B21;font-size:.88rem;}
.msg-info   {background:#EAF0FB;border-left:4px solid #3B6ECA;border-radius:8px;padding:.85rem 1rem;margin:.7rem 0;color:#1A3A6E;font-size:.88rem;}


.fancy-divider{border:none;height:1px;background:linear-gradient(to right,transparent,var(--parchment),transparent);margin:1.2rem 0;}

/* Rel chips */
.rel-chip{display:flex;align-items:center;gap:.6rem;background:var(--parchment);border-radius:10px;padding:.55rem .9rem;margin-bottom:.4rem;font-size:.86rem;}
.rel-type{font-weight:600;color:var(--bark);min-width:110px;}

/* Buttons */
[data-testid="stButton"]>button{border-radius:8px!important;font-family:'DM Sans',sans-serif!important;font-weight:500!important;font-size:.86rem!important;background:#ffffff!important;color:#1C1C1C!important;border:1.5px solid #E8E0D4!important;}
[data-testid="stButton"]>button[kind="primary"]{background:linear-gradient(135deg,#5C3D2E,#3B5249)!important;border:none!important;color:#ffffff!important;}

/* Dashboard banner */
.namaste-banner{background:linear-gradient(120deg,var(--bark) 0%,#7A4F35 40%,var(--moss) 100%);border-radius:16px;padding:1.6rem 1.8rem;display:flex;align-items:center;gap:1.4rem;margin-bottom:1.2rem;position:relative;overflow:hidden;}
.namaste-banner::after{content:'🌿';position:absolute;right:2rem;top:50%;transform:translateY(-50%);font-size:3.5rem;opacity:.15;}
.namaste-title{font-family:'Cormorant Garamond',serif;font-size:1.75rem;font-weight:700;color:var(--gold);line-height:1.1;}
.namaste-sub{font-size:.82rem;color:rgba(255,255,255,.72);margin-top:.2rem;}

/* Stat grid */
.stat-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:.8rem;margin-bottom:1.2rem;}
.stat-card{background:white;border-radius:13px;padding:1.1rem 1rem;box-shadow:0 2px 14px var(--shadow);border:1px solid var(--parchment);text-align:center;transition:transform .15s;}
.stat-card:hover{transform:translateY(-2px);}
.stat-icon{font-size:1.5rem;margin-bottom:.25rem;}
.stat-num{font-family:'Cormorant Garamond',serif;font-size:2rem;font-weight:700;color:var(--bark);line-height:1;}
.stat-label{font-size:.68rem;text-transform:uppercase;letter-spacing:1.2px;color:var(--mist);margin-top:.2rem;}

/* Activity feed */
.feed-card{background:white;border-radius:14px;padding:1.3rem 1.5rem;box-shadow:0 2px 14px var(--shadow);border:1px solid var(--parchment);margin-bottom:1.2rem;}
.feed-title{font-family:'Cormorant Garamond',serif;font-size:1.2rem;font-weight:600;color:var(--bark);margin-bottom:.9rem;display:flex;align-items:center;gap:.45rem;}
.feed-item{display:flex;align-items:flex-start;gap:.85rem;padding:.65rem 0;border-bottom:1px solid var(--parchment);}
.feed-item:last-child{border-bottom:none;padding-bottom:0;}
.feed-dot{width:9px;height:9px;border-radius:50%;background:var(--gold);flex-shrink:0;margin-top:.35rem;}
.feed-dot.green{background:var(--moss);}
.feed-dot.rust{background:var(--rust);}
.feed-dot.purple{background:#7C3AED;}
.feed-text{font-size:.85rem;color:var(--ink);line-height:1.45;}
.feed-time{font-size:.72rem;color:var(--mist);margin-top:.12rem;}
.feed-empty{color:var(--mist);font-size:.86rem;text-align:center;padding:1.5rem 0;}

/* Search */
.search-hero{background:linear-gradient(135deg,var(--bark),var(--moss));border-radius:14px;padding:1.8rem;margin-bottom:1.2rem;}
.search-hero-title{font-family:'Cormorant Garamond',serif;font-size:1.5rem;font-weight:700;color:var(--gold);margin-bottom:.7rem;}
.filter-strip{background:white;border-radius:12px;padding:1.1rem 1.3rem;box-shadow:0 2px 10px var(--shadow);border:1px solid var(--parchment);margin-bottom:1rem;}
.member-card{background:white;border-radius:14px;padding:1.2rem 1rem;text-align:center;box-shadow:0 2px 12px var(--shadow);border:1.5px solid var(--parchment);transition:all .18s;}
.member-card:hover{border-color:var(--gold);transform:translateY(-3px);box-shadow:0 6px 20px rgba(92,61,46,.14);}
.member-card-name{font-family:'Cormorant Garamond',serif;font-size:1rem;font-weight:700;color:var(--bark);margin-top:.5rem;margin-bottom:.15rem;}
.member-card-dynasty{font-size:.73rem;color:var(--mist);}
.member-list-row{display:flex;align-items:center;gap:.9rem;background:white;border-radius:12px;padding:.8rem 1rem;margin-bottom:.4rem;box-shadow:0 1px 7px var(--shadow);border:1px solid var(--parchment);transition:all .14s;}
.member-list-row:hover{border-color:var(--gold);background:#FFFBF2;}
.member-list-name{font-family:'Cormorant Garamond',serif;font-weight:700;font-size:.95rem;color:var(--bark);}
.member-list-meta{font-size:.76rem;color:var(--mist);}

/* Detailed profile */
.dp-hero{background:linear-gradient(135deg,var(--bark),var(--moss));border-radius:18px;padding:2.2rem 2rem;margin-bottom:1.2rem;position:relative;overflow:hidden;}
.dp-hero::after{content:'🌳';position:absolute;right:2rem;bottom:-10px;font-size:5.5rem;opacity:.1;}
.dp-hero-name{font-family:'Cormorant Garamond',serif;font-size:2rem;font-weight:700;color:var(--gold);}
.dp-hero-meta{font-size:.85rem;color:rgba(255,255,255,.74);margin-top:.35rem;}
.dp-section{background:white;border-radius:14px;padding:1.4rem;box-shadow:0 2px 14px var(--shadow);border:1px solid var(--parchment);margin-bottom:1rem;}
.dp-section-title{font-family:'Cormorant Garamond',serif;font-size:1.15rem;font-weight:600;color:var(--bark);margin-bottom:.9rem;display:flex;align-items:center;gap:.45rem;}
.dp-stat{text-align:center;padding:.7rem;}
.dp-stat-num{font-family:'Cormorant Garamond',serif;font-size:1.7rem;font-weight:700;color:var(--bark);}
.dp-stat-lbl{font-size:.68rem;text-transform:uppercase;letter-spacing:1px;color:var(--mist);}
.dp-bio{font-size:.9rem;line-height:1.7;color:var(--ink);font-style:italic;border-left:3px solid var(--gold);padding-left:1rem;}
.dp-rel-card{background:var(--parchment);border-radius:10px;padding:.65rem .9rem;display:flex;align-items:center;gap:.65rem;margin-bottom:.4rem;}
.dp-rel-name{font-weight:600;font-size:.86rem;color:var(--bark);}
.dp-rel-type{font-size:.73rem;color:var(--mist);}
.privacy-label{font-size:.86rem;color:var(--ink);}
.privacy-hint{font-size:.73rem;color:var(--mist);}

/* Tree */
.tree-container{background:white;border-radius:16px;overflow:hidden;box-shadow:0 4px 28px var(--shadow);border:1px solid var(--parchment);margin-bottom:1.2rem;}

/* Profile modal */
.profile-modal{background:white;border-radius:16px;padding:1.8rem;box-shadow:0 4px 28px rgba(28,28,28,.15);border:1.5px solid var(--parchment);margin-bottom:1.2rem;}
.profile-detail-key{color:var(--mist);font-size:.7rem;text-transform:uppercase;letter-spacing:1px;}

/* === MEMORY PRESERVATION === */

/* Album grid */
.album-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:1rem;margin-top:.8rem;}
.album-card{background:white;border-radius:14px;overflow:hidden;box-shadow:0 2px 14px var(--shadow);border:1.5px solid var(--parchment);cursor:pointer;transition:all .18s;}
.album-card:hover{border-color:var(--gold);transform:translateY(-3px);box-shadow:0 6px 20px rgba(92,61,46,.14);}
.album-cover{width:100%;height:140px;object-fit:cover;background:linear-gradient(135deg,var(--bark),var(--moss));}
.album-cover-placeholder{width:100%;height:140px;display:flex;align-items:center;justify-content:center;font-size:3rem;background:linear-gradient(135deg,#F0EBE1,#E8DDD0);}
.album-info{padding:.9rem;}
.album-title{font-family:'Cormorant Garamond',serif;font-size:1rem;font-weight:700;color:var(--bark);}
.album-meta{font-size:.73rem;color:var(--mist);margin-top:.2rem;}

/* Media grid */
.media-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:.7rem;}
.media-thumb{border-radius:10px;overflow:hidden;cursor:pointer;position:relative;aspect-ratio:1;transition:all .15s;}
.media-thumb:hover .media-overlay{opacity:1;}
.media-thumb img{width:100%;height:100%;object-fit:cover;}
.media-overlay{position:absolute;inset:0;background:rgba(0,0,0,.45);opacity:0;transition:opacity .15s;display:flex;align-items:flex-end;padding:.5rem;}
.media-caption{color:white;font-size:.73rem;line-height:1.3;}

/* Diary */
.diary-entry{background:white;border-radius:14px;padding:1.4rem;box-shadow:0 2px 14px var(--shadow);border:1.5px solid var(--parchment);margin-bottom:.9rem;transition:all .15s;cursor:pointer;}
.diary-entry:hover{border-color:var(--gold);}
.diary-date{font-size:.72rem;text-transform:uppercase;letter-spacing:1.2px;color:var(--mist);margin-bottom:.3rem;}
.diary-title{font-family:'Cormorant Garamond',serif;font-size:1.2rem;font-weight:700;color:var(--bark);margin-bottom:.4rem;}
.diary-preview{font-size:.86rem;color:var(--mist);line-height:1.55;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;}
.diary-mood{font-size:1.2rem;float:right;margin-left:.5rem;}
.diary-full-content{font-size:.92rem;line-height:1.75;color:var(--ink);white-space:pre-wrap;}

/* Timeline */
.timeline-wrap{position:relative;padding-left:2rem;margin-top:.5rem;}
.timeline-wrap::before{content:'';position:absolute;left:.5rem;top:0;bottom:0;width:2px;background:linear-gradient(to bottom,var(--gold),var(--moss));}
.tl-event{position:relative;margin-bottom:1.4rem;}
.tl-dot{position:absolute;left:-1.65rem;top:.3rem;width:14px;height:14px;border-radius:50%;background:var(--gold);border:2.5px solid white;box-shadow:0 0 0 2px var(--gold);}
.tl-card{background:white;border-radius:13px;padding:1.1rem 1.3rem;box-shadow:0 2px 12px var(--shadow);border:1.5px solid var(--parchment);transition:all .15s;}
.tl-card:hover{border-color:var(--gold);}
.tl-event-type{font-size:.7rem;text-transform:uppercase;letter-spacing:1.2px;color:var(--mist);margin-bottom:.2rem;}
.tl-title{font-family:'Cormorant Garamond',serif;font-size:1.1rem;font-weight:700;color:var(--bark);}
.tl-date{font-size:.78rem;color:var(--mist);}
.tl-desc{font-size:.84rem;color:var(--mist);margin-top:.4rem;line-height:1.5;}
.tl-loc{font-size:.76rem;color:var(--mist);margin-top:.3rem;}

/* Photo upload zone */
.photo-upload-zone{border:2px dashed var(--gold);border-radius:12px;padding:1.1rem;text-align:center;background:#FFFBF2;margin-bottom:.9rem;}
.photo-preview-wrap{display:flex;flex-direction:column;align-items:center;gap:.55rem;margin-bottom:.9rem;}

/* Tabs */
[data-baseweb="tab-list"]{border-bottom:2px solid var(--parchment)!important;}
[data-baseweb="tab"]{font-family:'DM Sans',sans-serif!important;}

/* Search result */
.search-result{background:var(--parchment);border-radius:8px;padding:.65rem .9rem;margin:.25rem 0;font-size:.86rem;}

/* Slideshow */
.slideshow-img{width:100%;max-height:500px;object-fit:contain;border-radius:12px;background:#1a1a1a;}

@media (prefers-color-scheme: dark) {
  :root{
    --cream:#1A1612; --parchment:#2A2320; --bark:#E8C99A; --moss:#7DBF9E;
    --gold:#E8B84B; --rust:#E8845A; --ink:#F0EBE1; --mist:#A8B8AA;
    --shadow:rgba(0,0,0,0.40); --card-bg:#242018;
  }
  html,body,[data-testid="stAppViewContainer"]{background:var(--cream)!important;color:var(--ink)!important;}
  .card,.stat-card,.feed-card,.dp-section,.member-card,.member-list-row,
  .album-card,.diary-entry,.tl-card,.filter-strip,.profile-modal,
  .search-result,.rel-chip,.dp-rel-card{background:var(--card-bg)!important;border-color:var(--parchment)!important;}
  .member-list-row:hover{background:#2E2820!important;}
  .photo-upload-zone{background:#2A2218!important;border-color:var(--gold)!important;}
  .badge-gold{background:#3A2E10!important;color:#E8C47A!important;border-color:#8A6A20!important;}
  .badge-green{background:#0F2A1A!important;color:#7DBF9E!important;border-color:#2A6A4A!important;}
  .badge-blue{background:#0F1A3A!important;color:#7A9AE8!important;border-color:#2A4AAA!important;}
  .badge-purple{background:#1A0F3A!important;color:#A87AE8!important;border-color:#5A2AAA!important;}
  .badge-red{background:#3A0F0F!important;color:#E87A7A!important;border-color:#AA2A2A!important;}
  .msg-success{background:#0F2A1A!important;border-color:var(--moss)!important;color:#7DBF9E!important;}
  .msg-error{background:#2A0F0F!important;border-color:#C0392B!important;color:#E87A7A!important;}
  .msg-info{background:#0F1A3A!important;border-color:#3B6ECA!important;color:#7A9AE8!important;}
  .fancy-divider{background:linear-gradient(to right,transparent,var(--parchment),transparent)!important;}
  .diary-preview,.tl-desc{color:var(--mist)!important;}
  .dp-stat-num,.stat-num,.card-title,.dp-section-title,.member-card-name,
  .member-list-name,.diary-title,.tl-title,.album-title,.feed-title,
  .dp-hero-name,.namaste-title,.dp-rel-name,.rel-type{color:var(--bark)!important;}
  .tl-dot{border-color:var(--card-bg)!important;}
  [data-testid="stButton"]>button{background:var(--card-bg)!important;color:var(--ink)!important;border-color:var(--parchment)!important;}
  [data-testid="stButton"]>button[kind="primary"]{background:linear-gradient(135deg,var(--bark),var(--moss))!important;color:#1A1612!important;}
  [data-baseweb="tab-list"]{border-color:var(--parchment)!important;}
  [data-testid="stTextInput"] input,[data-testid="stTextArea"] textarea,
  [data-baseweb="select"] div{background:var(--card-bg)!important;color:var(--ink)!important;border-color:var(--parchment)!important;}
}
</style>
""", unsafe_allow_html=True)

# ── Session state ─────────────────────────────────────────────────────────────
_defaults = {
    "page": "landing", "user": None,
    "otp_email": None,
    "reg_step": 1, "reg_data": {},
    "msg": None, "msg_type": "info",
    "viewed_profile": None,
    "search_view": "grid",
    "ds_query": "", "ds_gen": "All", "ds_city": "",
    "ds_age_min": 0, "ds_age_max": 120,
    "ds_occ": "", "ds_gender": "All",
    "tree_view": "Top-Down", "tree_zoom": 100,
    "dp_target_uid": None,
    # Album
    "current_album_id": None,
    "album_view": "grid",
    "slideshow_idx": 0,
    # Diary
    "diary_entry_id": None,
    "diary_mode": "list",  # list | view | edit | new
    # Timeline
    "tl_filter": "All",
    "tl_branch": "Full",
    # Dashboard tab (use index, not jump_tab)
    "active_tab": 0,
}
for k, v in _defaults.items():
    if k not in st.session_state:
        st.session_state[k] = v

def show_msg():
    if st.session_state.msg:
        css = {"success": "msg-success", "error": "msg-error", "info": "msg-info"}.get(st.session_state.msg_type, "msg-info")
        st.markdown(f'<div class="{css}">{st.session_state.msg}</div>', unsafe_allow_html=True)
        st.session_state.msg = None

def set_msg(t, k="info"):
    st.session_state.msg = t
    st.session_state.msg_type = k

def goto(p):
    st.session_state.page = p
    st.session_state.msg = None

def render_hero():
    st.markdown("""
    <div class="hero">
        <div class="hero-title">🌳 VanshaVriksha</div>
        <div class="hero-sub">Preserve your dynasty · Connect generations · Build your family tree</div>
    </div>""", unsafe_allow_html=True)

def _infer_generation(age):
    if age < 18:  return "Gen Z (< 18)"
    if age < 35:  return "Millennial (18–34)"
    if age < 55:  return "Gen X (35–54)"
    if age < 75:  return "Boomer (55–74)"
    return "Senior (75+)"

def fmt_feed_time(ts):
    if not ts: return ""
    if hasattr(ts, "tzinfo") and ts.tzinfo:
        ts = ts.replace(tzinfo=None)
    diff = datetime.utcnow() - ts
    if diff.days == 0:
        h = diff.seconds // 3600
        if h == 0:
            m = diff.seconds // 60
            return f"{m}m ago" if m > 0 else "just now"
        return f"{h}h ago"
    if diff.days < 7:  return f"{diff.days}d ago"
    if diff.days < 30: return f"{diff.days // 7}w ago"
    return ts.strftime("%d %b %Y")

def ensure_dob(val):
    if isinstance(val, date): return val
    return date.fromisoformat(str(val))

# ══════════════════════════════════════════════════════════════════════════════
# LANDING
# ══════════════════════════════════════════════════════════════════════════════
def page_landing():
    render_hero()
    if _db_error:
        st.markdown(f'<div class="msg-error">🔌 DB not connected. Please try again later.</div>', unsafe_allow_html=True)

    c1, c2, c3 = st.columns([1, 1.2, 1])
    with c2:
        st.markdown('<div class="card-title">Welcome</div>', unsafe_allow_html=True)
        a, b = st.columns(2)
        with a:
            if st.button("🔑 Login", use_container_width=True, type="primary"):
                goto("login"); st.rerun()
        with b:
            if st.button("✨ Register", use_container_width=True):
                goto("register"); st.rerun()

    st.markdown("---")
    cols = st.columns(3)
    features = [
        ("🏰", "Dynasty Registry", "Connect every member under your family dynasty name."),
        ("🔗", "Family Links", "Map parents, siblings, spouses, children & grandparents."),
        ("🔍", "Smart Discovery", "Search & find relatives across the entire platform."),
    ]
    for col, (icon, title, desc) in zip(cols, features):
        with col:
            st.markdown(f'<div class="card" style="text-align:center;padding:1.3rem 1rem;"><div style="font-size:1.8rem;margin-bottom:.4rem;">{icon}</div><div style="font-family:\'Cormorant Garamond\',serif;font-size:1.05rem;font-weight:700;color:var(--bark);">{title}</div><div style="font-size:.8rem;color:var(--mist);margin-top:.35rem;">{desc}</div></div>', unsafe_allow_html=True)

# ══════════════════════════════════════════════════════════════════════════════
# LOGIN
# ══════════════════════════════════════════════════════════════════════════════
def page_login():
    render_hero(); show_msg()
    c1, c2, c3 = st.columns([1, 1.4, 1])
    with c2:
        st.markdown('<div class="card-title">🔑 Sign In</div>', unsafe_allow_html=True)
        email    = st.text_input("Email", placeholder="", key="li_email")
        password = st.text_input("Password", type="password", placeholder="", key="li_pass")

        if st.button("Login", type="primary", use_container_width=True):
            if not email or not password:
                set_msg("Fill in all fields.", "error")
            elif not db_ok():
                set_msg("Database not connected.", "error")
            else:
                u = get_user_email(email)
                if not u:
                    set_msg("No account with this email.", "error")
                elif not u["verified"]:
                    set_msg("Email not verified yet.", "error")
                elif not check_pw(password, u["password"]):
                    set_msg("Wrong password.", "error")
                else:
                    st.session_state.user = dict(u)
                    set_msg(f"Welcome back, {u['full_name']}! 🌿", "success")
                    goto("dashboard")
            st.rerun()

        st.markdown('<hr class="fancy-divider">', unsafe_allow_html=True)
        b1, b2 = st.columns(2)
        with b1:
            if st.button("← Back", use_container_width=True): goto("landing"); st.rerun()
        with b2:
            if st.button("Register →", use_container_width=True): goto("register"); st.rerun()

# ══════════════════════════════════════════════════════════════════════════════
# REGISTER — 3-step wizard
# ══════════════════════════════════════════════════════════════════════════════
def page_register():
    render_hero(); show_msg()
    step = st.session_state.reg_step
    st.progress(step / 2, text=f"Step {step} of 2")
    if step == 1: _step1()
    else: _step2()

def _step1():
    c1, c2, c3 = st.columns([.5, 2, .5])
    with c2:
        st.markdown('<div class="card-title">👤 Account Details</div>', unsafe_allow_html=True)
        d = st.session_state.reg_data
        full_name = st.text_input("Full Name *",    value=d.get("full_name", ""),    placeholder="")
        email     = st.text_input("Email *",        value=d.get("email", ""),        placeholder="")
        pass1     = st.text_input("Password *",     type="password",                 placeholder="")
        pass2     = st.text_input("Confirm Password *",  type="password",                 placeholder="")
        dob_val   = ensure_dob(d["dob"]) if d.get("dob") else None
        dob       = st.date_input("Date of Birth *", value=dob_val, min_value=date(1600, 1, 1), max_value=date.today(), format="DD/MM/YYYY")
        dynasty   = st.text_input("Dynasty Name *", value=d.get("dynasty_name", ""), placeholder="")
        st.caption("🏰 Dynasty name connects you with other family members.")

        b1, b2 = st.columns(2)
        with b1:
            if st.button("← Home", use_container_width=True): goto("landing"); st.rerun()
        with b2:
            if st.button("Continue →", type="primary", use_container_width=True):
                errs = []
                if not full_name.strip(): errs.append("Full Name required")
                if not email.strip() or not valid_email(email): errs.append("Valid email required")
                if len(pass1) < 8: errs.append("Password ≥ 8 chars")
                if pass1 != pass2: errs.append("Passwords don't match")
                if not dynasty.strip(): errs.append("Dynasty Name required")
                if dob is None: errs.append("Date of birth required")
                if errs:
                    set_msg("• " + "<br>• ".join(errs), "error")
                elif db_ok() and get_user_email(email):
                    set_msg("Email already registered.", "error")
                else:
                    d.update({"full_name": full_name.strip(), "email": email.lower().strip(),
                              "password": pass1, "dob": dob.isoformat(), "dynasty_name": dynasty.strip()})
                    st.session_state.reg_step = 2
                st.rerun()

def _step2():
    c1, c2, c3 = st.columns([.5, 2, .5])
    with c2:
        st.markdown('<div class="card-title">📋 Profile Details <span style="font-size:.8rem;color:var(--mist);">(Optional)</span></div>', unsafe_allow_html=True)
        d = st.session_state.reg_data
        opts         = ["Prefer not to say", "Male", "Female", "Other"]
        gender       = st.selectbox("Gender", opts, index=opts.index(d.get("gender", "Prefer not to say")))
        birth_city   = st.text_input("Birth City",   value=d.get("birth_city", ""),   placeholder="")
        current_city = st.text_input("Current City", value=d.get("current_city", ""), placeholder="")
        occupation   = st.text_input("Occupation",   value=d.get("occupation", ""),   placeholder="")
        religion     = st.text_input("Religion",     value=d.get("religion", ""),     placeholder="")
        caste        = st.text_input("Caste",        value=d.get("caste", ""),        placeholder="")
        gotram       = st.text_input("Gotram",       value=d.get("gotram", ""),       placeholder="")

        st.markdown('<hr class="fancy-divider">', unsafe_allow_html=True)
        st.markdown("**📷 Profile Photo** *(optional)*")
        photo_file = st.file_uploader(
            "Upload a photo (JPG/PNG, max 800 KB)",
            type=["jpg", "jpeg", "png", "webp"],
            key="reg_photo", label_visibility="collapsed",
        )

        if photo_file:
            photo_data, err = process_photo(photo_file)
            if err:
                set_msg(err, "error")
            else:
                d["profile_photo"] = photo_data
                initials = "".join(p[0].upper() for p in d.get("full_name", "?").split()[:2]) or "?"
                _reg_av = avatar_html(photo_data, initials, 80)
                st.markdown(
                    f'<div class="photo-preview-wrap">{_reg_av}'
                    f'<span style="font-size:.76rem;color:var(--mist);">Preview</span></div>',
                    unsafe_allow_html=True)

        b1, b2 = st.columns(2)
        with b1:
            if st.button("← Back", use_container_width=True): st.session_state.reg_step = 1; st.rerun()
        with b2:
            if st.button("✅ Register", type="primary", use_container_width=True):
                d.update({"gender": gender, "birth_city": birth_city.strip(),
          "current_city": current_city.strip(), "occupation": occupation.strip(),
          "religion": religion.strip(), "caste": caste.strip(), "gotram": gotram.strip()})
                if db_ok():
                    email = d["email"].lower().strip()
                    try:
                        row = q_exec_return("""
                            INSERT INTO users(full_name,email,password,dob,dynasty_name,
                                              gender,birth_city,current_city,occupation,
                                              religion,caste,gotram,
                                              profile_photo,verified)
                            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,TRUE)
                            RETURNING *""",
                            (d["full_name"], email, hash_pw(d["password"]),
                             d["dob"], d["dynasty_name"], d.get("gender", ""),
                             d.get("birth_city", ""), d.get("current_city", ""),
                             d.get("occupation", ""), d.get("religion", ""),
                             d.get("caste", ""), d.get("gotram", ""),
                             d.get("profile_photo", "")))

                        # q_exec_return commits before returning.  Clear the
                        # cached email lookup so a just-created account is
                        # immediately visible on the next rerun.
                        get_user_email.clear()
                        get_user.clear()

                        if not row:
                            raise RuntimeError("Registration INSERT returned no row")

                        st.session_state.user = dict(row)
                        st.session_state.reg_data = {}
                        st.session_state.reg_step = 1
                        set_msg(f"Welcome, {d['full_name']}! 🌳", "success")
                        goto("dashboard")
                    except psycopg2.errors.UniqueViolation:
                        # The DB is authoritative; don't report a vague
                        # registration failure for an already-used email.
                        get_user_email.clear()
                        if get_user_email(email):
                            set_msg("This email is already registered. Please log in.", "error")
                        else:
                            set_msg("This email is already registered. Please try again.", "error")
                    except Exception as e:
                        # Keep database details out of the UI, but preserve the
                        # real exception in Render logs for diagnosis.
                        print(f"Registration failed [{type(e).__name__}]: {e}", flush=True)
                        set_msg("Registration failed. Please try again.", "error")
                else:
                    set_msg("DB not connected.", "error")
                st.rerun()

# ══════════════════════════════════════════════════════════════════════════════
# DASHBOARD HELPERS
# ══════════════════════════════════════════════════════════════════════════════
def get_dashboard_stats(uid, dynasty):
    family_cnt  = q_one("SELECT COUNT(*) as c FROM family_links WHERE user_id=%s", (uid,))
    dynasty_cnt = q_one("SELECT COUNT(*) as c FROM users WHERE dynasty_name=%s", (dynasty,))
    album_cnt   = q_one("SELECT COUNT(*) as c FROM family_albums WHERE user_id=%s OR dynasty_name=%s", (uid, dynasty))
    diary_cnt   = q_one("SELECT COUNT(*) as c FROM family_diary WHERE user_id=%s AND is_draft=FALSE", (uid,))
    return (
        family_cnt["c"]  if family_cnt  else 0,
        dynasty_cnt["c"] if dynasty_cnt else 0,
        album_cnt["c"]   if album_cnt   else 0,
        diary_cnt["c"]   if diary_cnt   else 0,
    )

def get_activity_feed(uid, dynasty):
    feed = []
    links = q_all("""
        SELECT fl.member_name, fl.relation, fl.created_at, u.full_name as linked_name
        FROM family_links fl LEFT JOIN users u ON u.id = fl.member_id
        WHERE fl.user_id = %s ORDER BY fl.created_at DESC LIMIT 6
    """, (uid,))
    for lk in links:
        name = lk.get("linked_name") or lk["member_name"]
        feed.append({"type": "link", "text": f"You linked <strong>{name}</strong> as {lk['relation']}",
                     "time": lk["created_at"], "dot": "green"})

    new_members = q_all("""
        SELECT full_name, created_at FROM users
        WHERE dynasty_name=%s AND id!=%s ORDER BY created_at DESC LIMIT 4
    """, (dynasty, uid))
    for m in new_members:
        feed.append({"type": "member", "text": f"<strong>{m['full_name']}</strong> joined your dynasty",
                     "time": m["created_at"], "dot": "rust"})

    new_albums = q_all("""
        SELECT title, created_at FROM family_albums
        WHERE dynasty_name=%s ORDER BY created_at DESC LIMIT 3
    """, (dynasty,))
    for a in new_albums:
        feed.append({"type": "album", "text": f"Album <strong>{a['title']}</strong> was created",
                     "time": a["created_at"], "dot": "purple"})

    new_events = q_all("""
        SELECT title, event_type, created_at FROM family_timeline
        WHERE dynasty_name=%s ORDER BY created_at DESC LIMIT 3
    """, (dynasty,))
    for ev in new_events:
        feed.append({"type": "event", "text": f"Timeline: <strong>{ev['event_type']} — {ev['title']}</strong>",
                     "time": ev["created_at"], "dot": "gold"})

    feed.sort(key=lambda x: x["time"].replace(tzinfo=None) if x["time"] and hasattr(x["time"], "tzinfo") and x["time"].tzinfo else (x["time"] or datetime.min), reverse=True)
    return feed[:10]

def _render_namaste_banner(u, initials, age):
    first = u["full_name"].split()[0]
    h = datetime.utcnow().hour
    greeting = "Suprabhat" if h < 12 else ("Namaste" if h < 17 else "Shubh Sandhya")
    _banner_av   = avatar_html(u.get("profile_photo") or None, initials, 60)
    _city_info   = f"&nbsp;·&nbsp; 🏙️ {_esc(u['current_city'])}" if u.get('current_city') else "&nbsp;·&nbsp; 🏙️ —"
    _occ_info    = f"&nbsp;·&nbsp; 💼 {_esc(u['occupation'])}" if u.get('occupation') else ""
    st.markdown(f"""
    <div class="namaste-banner">
        {_banner_av}
        <div>
            <div class="namaste-title">{_esc(greeting)}, {_esc(first)}! 🙏</div>
            <div class="namaste-sub">
                🏰 {_esc(u['dynasty_name'])} Dynasty &nbsp;·&nbsp; 🎂 Age {age}
                {_city_info}{_occ_info}
            </div>
        </div>
    </div>""", unsafe_allow_html=True)

def _render_stat_cards(family_cnt, dynasty_cnt, album_cnt, diary_cnt):
    st.markdown(f"""
    <div class="stat-grid">
        <div class="stat-card"><div class="stat-icon">👨‍👩‍👧‍👦</div><div class="stat-num">{family_cnt}</div><div class="stat-label">Family Links</div></div>
        <div class="stat-card"><div class="stat-icon">🏰</div><div class="stat-num">{dynasty_cnt}</div><div class="stat-label">Dynasty Members</div></div>
        <div class="stat-card"><div class="stat-icon">📸</div><div class="stat-num">{album_cnt}</div><div class="stat-label">Albums</div></div>
        <div class="stat-card"><div class="stat-icon">📖</div><div class="stat-num">{diary_cnt}</div><div class="stat-label">Diary Entries</div></div>
    </div>""", unsafe_allow_html=True)

# ══════════════════════════════════════════════════════════════════════════════
# 2.4  DETAILED MEMBER PROFILE
# ══════════════════════════════════════════════════════════════════════════════
def _detailed_profile_tab(current_uid):
    target_uid = st.session_state.get("dp_target_uid") or current_uid
    u = get_user(target_uid)
    if not u:
        st.markdown('<div class="msg-error">Profile not found.</div>', unsafe_allow_html=True)
        return
    u = dict(u)
    is_self = (target_uid == current_uid)
    dob     = ensure_dob(u["dob"])
    age     = calc_age(dob)
    initials = "".join(p[0].upper() for p in u["full_name"].split()[:2])
    links   = get_links(target_uid)
    priv_dob   = u.get("privacy_dob",   True)
    priv_email = u.get("privacy_email", False)
    priv_city  = u.get("privacy_city",  True)
    priv_occ   = u.get("privacy_occ",   True)

    if not is_self and st.session_state.get("dp_target_uid"):
        if st.button("← Back to my profile", key="dp_back"):
            st.session_state.dp_target_uid = None; st.rerun()

    _age_meta    = f"&nbsp;·&nbsp; 🎂 Age {age}" if priv_dob or is_self else ""
    _city_meta   = f"&nbsp;·&nbsp; 🏙️ {_esc(u['current_city'])}" if (priv_city or is_self) and u.get('current_city') else ("&nbsp;·&nbsp; 🏙️ —" if is_self else "")
    _verified_b  = '<span class="badge badge-green">✓ Verified</span>' if u.get("verified") else ""
    _occ_b       = f'<span class="badge badge-blue">💼 {_esc(u["occupation"])}</span>' if (priv_occ or is_self) and u.get("occupation") else ""
    _hero_av     = avatar_html(u.get("profile_photo") or None, initials, 90)
    st.markdown(f"""
    <div class="dp-hero">
        <div style="display:flex;align-items:center;gap:1.4rem;">
            {_hero_av}
            <div>
                <div class="dp-hero-name">{_esc(u['full_name'])}</div>
                <div class="dp-hero-meta">
                    🏰 {_esc(u['dynasty_name'])} &nbsp;·&nbsp; {_infer_generation(age)}
                    {_age_meta}{_city_meta}
                </div>
                <div style="margin-top:.55rem;display:flex;flex-wrap:wrap;gap:.3rem;">
                    <span class="badge badge-gold">🌳 {len(links)} Family Links</span>
                    {_verified_b}{_occ_b}
                </div>
            </div>
        </div>
    </div>""", unsafe_allow_html=True)

    st.markdown(f"""
    <div class="dp-section">
        <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:0;text-align:center;">
            <div class="dp-stat" style="border-right:1px solid var(--parchment);">
                <div class="dp-stat-num">{len(links)}</div><div class="dp-stat-lbl">Family Links</div>
            </div>
            <div class="dp-stat" style="border-right:1px solid var(--parchment);">
                <div class="dp-stat-num">{sum(1 for lk in links if lk.get("member_id"))}</div><div class="dp-stat-lbl">Verified</div>
            </div>
            <div class="dp-stat" style="border-right:1px solid var(--parchment);">
                <div class="dp-stat-num">{age}</div><div class="dp-stat-lbl">Age</div>
            </div>
            <div class="dp-stat">
                <div class="dp-stat-num">{len(set(lk["relation"] for lk in links))}</div><div class="dp-stat-lbl">Relation Types</div>
            </div>
        </div>
    </div>""", unsafe_allow_html=True)

    col_left, col_right = st.columns([3, 2])
    with col_left:
        st.markdown('<div class="dp-section-title">👤 Personal Details</div>', unsafe_allow_html=True)
        details = []
        if priv_dob or is_self:
            details.append(("🎂 Date of Birth", dob.strftime("%d %B %Y")))
        details.append(("⚧ Gender", u.get("gender") or "—"))
        if u.get("birth_city"): details.append(("🏡 Birth City", u["birth_city"]))
        if (priv_city or is_self) and u.get("current_city"): details.append(("🏙️ Current City", u["current_city"]))
        if (priv_occ  or is_self) and u.get("occupation"):   details.append(("💼 Occupation", u["occupation"]))
        if u.get("religion"):  details.append(("🛕 Religion", u["religion"]))
        if u.get("caste"):     details.append(("🏷️ Caste",    u["caste"]))
        if u.get("gotram"):    details.append(("🔱 Gotram",   u["gotram"]))
        if priv_email or is_self: details.append(("📧 Email", u.get("email", "—")))
        if u.get("created_at"): details.append(("📅 Member Since", u["created_at"].strftime("%B %Y")))
        for k, v in details:
            st.markdown(f"""
            <div style="display:flex;justify-content:space-between;padding:.4rem 0;border-bottom:1px solid var(--parchment);">
                <span style="font-size:.72rem;text-transform:uppercase;letter-spacing:1px;color:var(--mist);">{k}</span>
                <span style="font-size:.86rem;font-weight:500;color:var(--ink);">{v}</span>
            </div>""", unsafe_allow_html=True)

        bio = u.get("bio", "")
        if bio or is_self:
            st.markdown('<div class="dp-section-title">📖 About</div>', unsafe_allow_html=True)
            if bio:
                st.markdown(f'<div class="dp-bio">{_esc(bio)}</div>', unsafe_allow_html=True)
            else:
                st.markdown('<div style="color:var(--mist);font-size:.86rem;font-style:italic;">No bio written yet.</div>', unsafe_allow_html=True)
            if is_self:
                with st.expander("✏️ Edit Bio"):
                    new_bio = st.text_area("Your bio (max 300 chars)", value=bio, max_chars=300, key="dp_bio_edit")
                    if st.button("Save Bio", key="dp_bio_save", type="primary"):
                        q_exec("UPDATE users SET bio=%s WHERE id=%s", (new_bio.strip(), current_uid))
                        get_user.clear()
                        st.session_state.user = dict(get_user(current_uid))
                        set_msg("Bio updated! ✨", "success"); st.rerun()

    with col_right:
        st.markdown('<div class="dp-section-title">👨‍👩‍👧‍👦 Family Relations</div>', unsafe_allow_html=True)
        if links:
            grouped = {}
            for lk in links: grouped.setdefault(lk["relation"], []).append(lk)
            for group_label, group_rels in RELATION_GROUPS.items():
                hits = [r for r in group_rels if r in grouped]
                if not hits: continue
                st.markdown(f'<div style="font-size:.68rem;text-transform:uppercase;letter-spacing:1.1px;color:var(--mist);margin:.55rem 0 .25rem;">{group_label}</div>', unsafe_allow_html=True)
                for rel in hits:
                    for lk in grouped[rel]:
                        name = lk.get("linked_name") or lk["member_name"]
                        lk_init = "".join(p[0].upper() for p in name.split()[:2])
                        lk_age_str = ""
                        if lk.get("linked_dob"):
                            try: lk_age_str = f" · {calc_age(ensure_dob(lk['linked_dob']))}y"
                            except: pass
                        verified_badge = "✓" if lk.get("member_id") else ""
                        _lk_av = avatar_html(lk.get("linked_photo") or None, lk_init, 32)
                        st.markdown(f"""
                        <div class="dp-rel-card">
                            {_lk_av}
                            <div><div class="dp-rel-name">{_esc(name)} {verified_badge}</div>
                            <div class="dp-rel-type">{_esc(rel)}{lk_age_str}</div></div>
                        </div>""", unsafe_allow_html=True)
        else:
            st.markdown('<div style="color:var(--mist);font-size:.86rem;">No relations added yet.</div>', unsafe_allow_html=True)

        if is_self:
            st.markdown('<div class="dp-section-title">🔒 Privacy</div>', unsafe_allow_html=True)
            st.markdown('<div style="font-size:.76rem;color:var(--mist);margin-bottom:.7rem;">Control what others can see</div>', unsafe_allow_html=True)

            _PRIVACY_COLS = {"privacy_dob", "privacy_email", "privacy_city", "privacy_occ"}
            def privacy_toggle(label, hint, field, current_val, key):
                col_a, col_b = st.columns([3, 1])
                with col_a:
                    st.markdown(f'<div class="privacy-label">{label}</div><div class="privacy-hint">{hint}</div>', unsafe_allow_html=True)
                with col_b:
                    new_val = st.toggle("", value=current_val, key=key)
                if new_val != current_val:
                    if field not in _PRIVACY_COLS:
                        raise ValueError(f"Illegal column: {field}")
                    q_exec(f"UPDATE users SET {field}=%s WHERE id=%s", (new_val, current_uid))
                    get_user.clear()
                    st.session_state.user = dict(get_user(current_uid)); st.rerun()

            privacy_toggle("Show Date of Birth", "Visible to all members", "privacy_dob", priv_dob, "priv_dob_tog")
            st.markdown('<hr class="fancy-divider">', unsafe_allow_html=True)
            privacy_toggle("Show Email", "Visible to all members", "privacy_email", priv_email, "priv_email_tog")
            st.markdown('<hr class="fancy-divider">', unsafe_allow_html=True)
            privacy_toggle("Show City", "Current city visible", "privacy_city", priv_city, "priv_city_tog")
            st.markdown('<hr class="fancy-divider">', unsafe_allow_html=True)
            privacy_toggle("Show Occupation", "Job/career visible", "privacy_occ", priv_occ, "priv_occ_tog")

# ══════════════════════════════════════════════════════════════════════════════
# 2.5  INTERACTIVE FAMILY TREE
# ══════════════════════════════════════════════════════════════════════════════
def _build_tree_data(uid):
    """
    Build the family-tree graph from the stored bidirectional family_links.

    The old implementation guessed couples by taking the first spouse/sister/BIL
    and paired people by relation-name buckets. That breaks as soon as a family
    has multiple siblings, multiple spouses, or more than one in-law.

    This version treats family_links as graph edges:
      * spouseId is derived from an actual spouse link between two members
      * parent/child unions are derived from reciprocal parent/child links
      * ancestor couples are paired only when the database contains the spouse edge
      * relation labels remain the labels the user selected; the tree does not
        invent a relationship just because two people happen to share a category
    """
    u = get_user(uid)
    if not u:
        return {}, None

    u = dict(u)
    dob = ensure_dob(u["dob"])
    age = calc_age(dob)

    SPOUSE_RELS = {"Husband", "Wife", "Partner"}
    SIBLING_RELS = {"Brother", "Sister", "Stepbrother", "Stepsister"}
    CHILD_RELS = {"Son", "Daughter", "Stepson", "Stepdaughter"}
    PARENT_RELS = {"Father", "Mother", "Stepfather", "Stepmother"}
    ANCESTOR_PARENT_RELS = PARENT_RELS | {
        "Paternal Grandfather", "Paternal Grandmother",
        "Maternal Grandfather", "Maternal Grandmother",
        "Great-grandfather", "Great-grandmother",
        "Paternal Great-grandfather", "Paternal Great-grandmother",
        "Maternal Great-grandfather", "Maternal Great-grandmother",
    }
    DESCENDANT_CHILD_RELS = CHILD_RELS | {
        "Grandson", "Granddaughter", "Great-grandson", "Great-granddaughter"
    }
    NIECE_NEPHEW = {"Niece", "Nephew"}
    SIB_PIL_RELS = {
        "Sister's Father-in-law", "Sister's Mother-in-law",
        "Brother's Father-in-law", "Brother's Mother-in-law",
    }
    DESCENDANT_RELS = CHILD_RELS | {"Grandson", "Granddaughter",
                                     "Great-grandson", "Great-granddaughter"}
    ANCESTOR_RELS = PARENT_RELS | {
        "Paternal Grandfather", "Paternal Grandmother",
        "Maternal Grandfather", "Maternal Grandmother",
        "Great-grandfather", "Great-grandmother",
        "Paternal Great-grandfather", "Paternal Great-grandmother",
        "Maternal Great-grandfather", "Maternal Great-grandmother",
    }

    NODE_W = 175
    NODE_H = 90
    H_GAP = 40
    COUPLE_GAP = 8
    FAMILY_GAP = 80
    V_GAP = 110
    ROW_H = NODE_H + V_GAP

    # Direct links are what should be visible from the current user's tree.
    links = get_links(uid)

    # Pull reciprocal links for every registered person visible in this tree.
    # This is the critical fix: the relationship graph is reconstructed from
    # actual member-to-member edges instead of guessing from relation names.
    member_ids = {int(uid)}
    for lk in links:
        if lk.get("member_id"):
            try:
                member_ids.add(int(lk["member_id"]))
            except Exception:
                pass

    network_links = []
    if member_ids:
        network_links = q_all(
            """
            SELECT fl.*,
                   u.full_name AS linked_name,
                   u.dynasty_name AS linked_dynasty,
                   u.profile_photo AS linked_photo,
                   u.dob AS linked_dob,
                   u.gender AS linked_gender,
                   u.current_city AS linked_city,
                   u.occupation AS linked_occ
            FROM family_links fl
            LEFT JOIN users u ON u.id = fl.member_id
            WHERE fl.user_id = ANY(%s)
            """,
            (list(member_ids),)
        )

    # edge[(owner_id, target_id)] = canonical relation
    edge = {}
    for lk in network_links:
        owner = lk.get("user_id")
        target = lk.get("member_id")
        if owner is None or target is None:
            continue
        edge[(int(owner), int(target))] = normalize_relation(lk.get("relation", ""))

    # Expand the graph one hop beyond the current user's direct links.
    # Direct links alone are insufficient for sibling branches: e.g. the
    # current user may know Father + Paternal Grandfather, while the
    # Grandfather's other child (Paternal Uncle/Aunt) is stored on the
    # Grandfather's profile. Discover those registered relatives here.
    direct_member_ids = set(member_ids)
    expanded_owner_ids = set(direct_member_ids)

    if direct_member_ids:
        owner_links = q_all(
            """
            SELECT fl.*,
                   u.full_name AS linked_name,
                   u.dynasty_name AS linked_dynasty,
                   u.profile_photo AS linked_photo,
                   u.dob AS linked_dob,
                   u.gender AS linked_gender,
                   u.current_city AS linked_city,
                   u.occupation AS linked_occ
            FROM family_links fl
            LEFT JOIN users u ON u.id = fl.member_id
            WHERE fl.user_id = ANY(%s)
            """,
            (list(direct_member_ids),)
        )

        known_target_ids = {
            int(lk["member_id"]) for lk in links
            if lk.get("member_id") is not None
        }

        direct_relation_by_uid = {
            int(lk["member_id"]): normalize_relation(lk.get("relation", ""))
            for lk in links
            if lk.get("member_id") is not None
        }

        discovered = []
        for lk in owner_links:
            target_id = int(lk["member_id"])
            if target_id in known_target_ids or target_id == int(uid):
                continue

            owner_id = int(lk["user_id"])
            owner_rel = direct_relation_by_uid.get(owner_id, "")
            stored_rel = normalize_relation(lk.get("relation", ""))

            # Derive the target's relation to the current user from the
            # known owner's position in the family graph.
            derived_rel = None
            if owner_rel in {"Father", "Stepfather"}:
                if stored_rel in {"Brother", "Stepbrother"}:
                    derived_rel = "Paternal Uncle"
                elif stored_rel in {"Sister", "Stepsister"}:
                    derived_rel = "Paternal Aunt"
            elif owner_rel in {"Mother", "Stepmother"}:
                if stored_rel in {"Brother", "Stepbrother"}:
                    derived_rel = "Maternal Uncle"
                elif stored_rel in {"Sister", "Stepsister"}:
                    derived_rel = "Maternal Aunt"
            elif owner_rel == "Paternal Grandfather" or owner_rel == "Paternal Grandmother":
                if stored_rel in {"Son", "Stepson"}:
                    derived_rel = "Paternal Uncle"
                elif stored_rel in {"Daughter", "Stepdaughter"}:
                    derived_rel = "Paternal Aunt"
            elif owner_rel == "Maternal Grandfather" or owner_rel == "Maternal Grandmother":
                if stored_rel in {"Son", "Stepson"}:
                    derived_rel = "Maternal Uncle"
                elif stored_rel in {"Daughter", "Stepdaughter"}:
                    derived_rel = "Maternal Aunt"

            if not derived_rel:
                continue

            synthetic = dict(lk)
            synthetic["relation"] = derived_rel
            synthetic["member_name"] = lk.get("linked_name") or lk.get("member_name")
            synthetic["id"] = f"expanded_{owner_id}_{target_id}_{derived_rel}"
            discovered.append(synthetic)
            known_target_ids.add(target_id)

        # Also discover spouses of newly discovered blood-side relatives.
        discovered_ids = {
            int(lk["member_id"]) for lk in discovered
            if lk.get("member_id") is not None
        }
        if discovered_ids:
            spouse_rows = q_all(
                """
                SELECT fl.*,
                       u.full_name AS linked_name,
                       u.dynasty_name AS linked_dynasty,
                       u.profile_photo AS linked_photo,
                       u.dob AS linked_dob,
                       u.gender AS linked_gender,
                       u.current_city AS linked_city,
                       u.occupation AS linked_occ
                FROM family_links fl
                LEFT JOIN users u ON u.id = fl.member_id
                WHERE fl.user_id = ANY(%s)
                  AND fl.member_id IS NOT NULL
                  AND fl.relation IN ('Husband', 'Wife', 'Partner')
                """,
                (list(discovered_ids),)
            )

            blood_rel_by_id = {
                int(lk["member_id"]): normalize_relation(lk.get("relation", ""))
                for lk in discovered
                if lk.get("member_id") is not None
            }

            for lk in spouse_rows:
                target_id = int(lk["member_id"])
                if target_id in known_target_ids or target_id == int(uid):
                    continue

                owner_id = int(lk["user_id"])
                blood_rel = blood_rel_by_id.get(owner_id, "")
                if blood_rel == "Paternal Uncle":
                    derived_rel = "Paternal Uncle's Wife"
                elif blood_rel == "Paternal Aunt":
                    derived_rel = "Paternal Aunt's Husband"
                elif blood_rel == "Maternal Uncle":
                    derived_rel = "Maternal Uncle's Wife"
                elif blood_rel == "Maternal Aunt":
                    derived_rel = "Maternal Aunt's Husband"
                else:
                    continue

                synthetic = dict(lk)
                synthetic["relation"] = derived_rel
                synthetic["member_name"] = lk.get("linked_name") or lk.get("member_name")
                synthetic["id"] = f"expanded_spouse_{owner_id}_{target_id}_{derived_rel}"
                discovered.append(synthetic)
                known_target_ids.add(target_id)

        # Add only genuinely discovered nodes; direct user links remain the
        # primary source and keep their original relationship labels.
        links = list(links) + discovered

        # IMPORTANT: owner_links are the actual database edges that caused
        # the sibling branch to be discovered (e.g. Grandfather -> Uncle).
        # They must also enter the graph edge map; otherwise the Uncle node
        # appears visually but has no parent edge.
        network_links = list(network_links) + owner_links

        # Spouse rows for newly discovered relatives were not part of the
        # original network query, so include them in the relationship edge
        # graph as well. This lets actual Aunt↔Fufaji / Uncle↔Chachi edges
        # pair normally.
        if discovered_ids:
            network_links = list(network_links) + spouse_rows

    # Rebuild the edge map after graph expansion.
    edge = {}
    for lk in network_links:
        owner = lk.get("user_id")
        target = lk.get("member_id")
        if owner is None or target is None:
            continue
        edge[(int(owner), int(target))] = normalize_relation(lk.get("relation", ""))

    # Node id is stable for the current tree render.
    nodes = {}
    self_id = f"self_{uid}"
    nodes[self_id] = {
        "id": self_id,
        "label": u["full_name"],
        "age": age,
        "gen": 0,
        "photo": u.get("profile_photo", "") or "",
        "dynasty": u["dynasty_name"],
        "occupation": u.get("occupation", "") or "",
        "city": u.get("current_city", "") or "",
        "isSelf": True,
        "relation": "You",
        "verified": True,
        "uid": int(uid),
        "spouseId": None,
        "parentUnionKey": None,
        "isSpouse": False,
        "isSibling": False,
        "isBIL": False,
        "isNieceNephew": False,
        "isChild": False,
        "isParent": False,
    }

    for lk in links:
        nid = f"lk_{lk['id']}"
        name = lk.get("linked_name") or lk["member_name"]
        rel = normalize_relation(lk.get("relation", ""))
        go = RELATION_GEN.get(rel, 0)

        lk_age = None
        if lk.get("linked_dob"):
            try:
                lk_age = calc_age(ensure_dob(lk["linked_dob"]))
            except Exception:
                pass

        nodes[nid] = {
            "id": nid,
            "label": name,
            "age": lk_age,
            "gen": go,
            "photo": lk.get("linked_photo", "") or "",
            "dynasty": lk.get("linked_dynasty", "") or "",
            "occupation": lk.get("linked_occ", "") or "",
            "city": lk.get("linked_city", "") or "",
            "isSelf": False,
            "relation": rel,
            "verified": bool(lk.get("member_id")),
            "uid": int(lk["member_id"]) if lk.get("member_id") else None,
            "spouseId": None,
            "parentUnionKey": None,
            "isSpouse": rel in SPOUSE_RELS,
            "isSibling": rel in SIBLING_RELS,
            "isBIL": rel in {
                "Brother-in-law", "Husband's Brother",
                "Wife's Sister's Husband", "Husband's Sister",
                "Brother's Wife", "Wife's Sister",
            },
            "isNieceNephew": rel in NIECE_NEPHEW,
            "isChild": rel in CHILD_RELS,
            "isParent": rel in PARENT_RELS,
        }

    # Only registered members can have reciprocal graph evidence.
    uid_to_nid = {
        int(n["uid"]): nid
        for nid, n in nodes.items()
        if n.get("uid") is not None
    }

    def relation_between(a_uid, b_uid):
        if a_uid is None or b_uid is None:
            return None
        return edge.get((int(a_uid), int(b_uid)))

    def is_spouse_edge(a_uid, b_uid):
        return relation_between(a_uid, b_uid) in SPOUSE_RELS

    def is_parent_edge(parent_uid, child_uid):
        # Accept either stored direction because old data may have only one
        # reciprocal row. Do not infer from gender alone.
        a = relation_between(child_uid, parent_uid)
        b = relation_between(parent_uid, child_uid)
        return a in ANCESTOR_PARENT_RELS or b in DESCENDANT_CHILD_RELS

    def pair_actual_spouses(candidate_nids):
        """Return real spouse pairs; never pair two people merely by category."""
        allowed = set(candidate_nids)
        pairs = []
        used = set()
        for nid in candidate_nids:
            if nid in used:
                continue
            n = nodes[nid]
            target = None
            for other in candidate_nids:
                if other == nid or other in used:
                    continue
                o = nodes[other]
                if n.get("uid") and o.get("uid") and (
                    is_spouse_edge(n["uid"], o["uid"]) or
                    is_spouse_edge(o["uid"], n["uid"])
                ):
                    target = other
                    break
            if target:
                pairs.append((nid, target))
                used.update((nid, target))
        return pairs

    # ── Actual spouse graph ──────────────────────────────────────────────────
    all_nids = list(nodes.keys())
    spouse_pairs = pair_actual_spouses(all_nids)

    for a, b in spouse_pairs:
        nodes[a]["spouseId"] = b
        nodes[b]["spouseId"] = a

    # Safe fallback only for the current user's explicitly selected spouse.
    # This handles an old one-way/manual row without inventing sibling couples.
    direct_spouse_nids = [
        nid for nid, n in nodes.items()
        if not n["isSelf"] and n["relation"] in SPOUSE_RELS
    ]
    if not nodes[self_id].get("spouseId") and len(direct_spouse_nids) == 1:
        sp = direct_spouse_nids[0]
        nodes[self_id]["spouseId"] = sp
        nodes[sp]["spouseId"] = self_id

    sibling_ids_all = [
        nid for nid, n in nodes.items()
        if not n["isSelf"] and n["relation"] in SIBLING_RELS
    ]

    # ── Generation buckets ───────────────────────────────────────────────────
    by_gen = {}
    for nid, n in nodes.items():
        by_gen.setdefault(n["gen"], []).append(nid)

    # ── Determine each descendant's actual parent union ─────────────────────
    for nid, n in nodes.items():
        if n["isSelf"] or not n.get("uid"):
            continue

        parent_nids = []
        for pid, p in nodes.items():
            if pid == nid or not p.get("uid"):
                continue
            if is_parent_edge(p["uid"], n["uid"]):
                parent_nids.append(pid)

        # Prefer an actual parent in the current user's generation.
        gen0_parents = [p for p in parent_nids if nodes[p]["gen"] == 0]
        if gen0_parents:
            if any(p == self_id or p == nodes[self_id].get("spouseId")
                   for p in gen0_parents):
                n["parentUnionKey"] = "union_you"
            elif any(p in sibling_ids_all for p in gen0_parents):
                n["parentUnionKey"] = "union_sib"

        # If reciprocal parent data is incomplete, the direct relation still
        # gives a safe fallback for the common Indian-family-tree cases.
        if n.get("parentUnionKey") is None:
            if n["relation"] in CHILD_RELS:
                n["parentUnionKey"] = "union_you"
            elif n["relation"] in NIECE_NEPHEW:
                n["parentUnionKey"] = "union_sib"

    # ── Ancestor couples from actual spouse + parent/child edges ────────────
    ancestor_couples = []
    ancestor_coupled = set()

    ANCESTOR_RELS_BY_GEN = {
        -1: PARENT_RELS,
        -2: {
            "Paternal Grandfather", "Paternal Grandmother",
            "Maternal Grandfather", "Maternal Grandmother",
        },
        -3: {
            "Great-grandfather", "Great-grandmother",
            "Paternal Great-grandfather", "Paternal Great-grandmother",
            "Maternal Great-grandfather", "Maternal Great-grandmother",
        },
    }

    for gen_level in sorted([g for g in by_gen if g < 0], reverse=True):
        # Only actual ancestors participate in the ancestor/parent chain.
        # Aunts, uncles and their spouses may share gen -1 visually, but they
        # are side relatives and must never be connected to the current user
        # as parents.
        allowed_ancestor = ANCESTOR_RELS_BY_GEN.get(gen_level, set())
        gen_nids = [
            nid for nid in by_gen[gen_level]
            if nodes[nid].get("relation") in allowed_ancestor
        ]
        pairs = pair_actual_spouses(gen_nids)

        for a, b in pairs:
            # For gen -1, the JS parent section expects the couple as a parent
            # couple. For lower generations we also store their specific child.
            child_nids = []
            if gen_level < -1:
                child_candidates = by_gen.get(gen_level + 1, [])
                for child in child_candidates:
                    cu = nodes[child].get("uid")
                    if not cu:
                        continue
                    if (
                        is_parent_edge(nodes[a].get("uid"), cu)
                        or is_parent_edge(nodes[b].get("uid"), cu)
                    ):
                        child_nids.append(child)

            ancestor_couples.append({
                "nid_a": a,
                "nid_b": b,
                "gen": gen_level,
                "child_nid": child_nids[0] if child_nids else None,
                "child_nids": child_nids,
                "isSibPil": False,
            })
            ancestor_coupled.update((a, b))

    # ── Sister/BIL and Brother/SIL couples are also resolved from graph data ─
    # There is deliberately NO "first sister + first BIL" pairing anymore.
    sibling_couples = []
    for sibling in sibling_ids_all:
        sp = nodes[sibling].get("spouseId")
        if sp and sp in nodes:
            sibling_couples.append([sibling, sp])

    # ── Parents of a sibling's spouse (Sister's PIL / Brother's PIL) ────────
    # Their child is identified by the actual parent edge, not by whichever BIL
    # happens to be first in the list.
    gen0_nids = by_gen.get(0, [])
    for gen_nid in by_gen.get(-1, []):
        rel = nodes[gen_nid]["relation"]
        if rel not in SIB_PIL_RELS or gen_nid in ancestor_coupled:
            continue

        child_nid = None
        for candidate in gen0_nids:
            if candidate in sibling_ids_all and nodes[candidate].get("spouseId"):
                spouse_nid = nodes[candidate]["spouseId"]
                if spouse_nid and nodes[spouse_nid].get("uid") and nodes[gen_nid].get("uid"):
                    if is_parent_edge(nodes[gen_nid]["uid"], nodes[spouse_nid]["uid"]):
                        child_nid = spouse_nid
                        break

        if child_nid:
            # Pair the two PIL records only if they are actually spouses.
            mate = next(
                (
                    other for other in by_gen.get(-1, [])
                    if other != gen_nid
                    and nodes[other]["relation"] in SIB_PIL_RELS
                    and nodes[other].get("uid")
                    and nodes[gen_nid].get("uid")
                    and (
                        is_spouse_edge(nodes[gen_nid]["uid"], nodes[other].get("uid"))
                        or is_spouse_edge(nodes[other].get("uid"), nodes[gen_nid]["uid"])
                    )
                ),
                None,
            )
            if mate and mate not in ancestor_coupled:
                nodes[gen_nid]["spouseId"] = mate
                nodes[mate]["spouseId"] = gen_nid
                ancestor_coupled.update((gen_nid, mate))
                ancestor_couples.append({
                    "nid_a": gen_nid,
                    "nid_b": mate,
                    "gen": -1,
                    "child_nid": child_nid,
                    "isSibPil": True,
                })

    # ── Layout helpers ───────────────────────────────────────────────────────
    def unit_width(unit):
        return len(unit) * NODE_W + max(0, len(unit) - 1) * COUPLE_GAP

    def make_gen0_units():
        used = set()
        units = []

        # Keep the user's own couple in the visual centre.
        if nodes[self_id].get("spouseId"):
            sp = nodes[self_id]["spouseId"]
            units.append([self_id, sp])
            used.update((self_id, sp))
        else:
            units.append([self_id])
            used.add(self_id)

        # Each real sibling couple is its own unit. No sibling is paired with
        # somebody else merely because both are classified as in-laws.
        for sib in sibling_ids_all:
            if sib in used:
                continue
            sp = nodes[sib].get("spouseId")
            if sp and sp in nodes and sp not in used:
                units.insert(0, [sib, sp])
                used.update((sib, sp))
            else:
                units.insert(0, [sib])
                used.add(sib)

        # Any remaining gen-0 relatives are shown individually/coupled if the
        # database proves the couple.
        for a, b in spouse_pairs:
            if nodes[a]["gen"] != 0 or nodes[b]["gen"] != 0:
                continue
            if a not in used and b not in used:
                units.insert(0, [a, b])
                used.update((a, b))

        for nid in by_gen.get(0, []):
            if nid not in used:
                units.insert(0, [nid])
                used.add(nid)

        # Move the user's unit back to the centre after adding left-side units.
        user_unit = next((x for x in units if self_id in x), None)
        units = [x for x in units if x is not user_unit]
        left = [x for i, x in enumerate(units) if i % 2 == 0]
        right = [x for i, x in enumerate(units) if i % 2 == 1]
        return left + [user_unit] + right

    # ── PASS 1: Generation 0 ─────────────────────────────────────────────────
    y0 = 0
    gen0_units = make_gen0_units()
    total_g0_w = sum(unit_width(x) for x in gen0_units) + max(0, len(gen0_units) - 1) * FAMILY_GAP
    cur_x = -(total_g0_w / 2) + NODE_W / 2

    for unit in gen0_units:
        for j, nid in enumerate(unit):
            nodes[nid]["x"] = cur_x + j * (NODE_W + COUPLE_GAP)
            nodes[nid]["y"] = y0
        cur_x += unit_width(unit) + FAMILY_GAP

    # Union points for the two principal branches.
    if nodes[self_id].get("spouseId"):
        union_you_x = (
            nodes[self_id]["x"] + nodes[nodes[self_id]["spouseId"]]["x"]
        ) / 2
    else:
        union_you_x = nodes[self_id]["x"]

    sibling_union_candidates = [
        ((nodes[s]["x"] + nodes[nodes[s]["spouseId"]]["x"]) / 2)
        for s in sibling_ids_all
        if nodes[s].get("spouseId") and nodes[s]["spouseId"] in nodes
    ]
    if sibling_union_candidates:
        union_sib_x = sum(sibling_union_candidates) / len(sibling_union_candidates)
    elif sibling_ids_all:
        union_sib_x = sum(nodes[s]["x"] for s in sibling_ids_all) / len(sibling_ids_all)
    else:
        union_sib_x = union_you_x

    # ── PASS 2: Generation +1 ────────────────────────────────────────────────
    # Build descendant groups defensively. A direct Son/Daughter relation
    # is unambiguously a child of the current user unless graph evidence has
    # already assigned that person to a different proven union.
    you_children = [
        nid for nid, n in nodes.items()
        if n.get("parentUnionKey") == "union_you"
        or (
            n.get("parentUnionKey") is None
            and n.get("relation") in CHILD_RELS
        )
    ]
    sib_children = [
        nid for nid, n in nodes.items()
        if n.get("parentUnionKey") == "union_sib"
        and nid not in you_children
    ]

    # Persist the fallback assignment so both layout and JS use the same
    # relationship decision.
    for nid in you_children:
        nodes[nid]["parentUnionKey"] = "union_you"
    for nid in sib_children:
        nodes[nid]["parentUnionKey"] = "union_sib"

    def place_group_under(nids, center_x, y):
        if not nids:
            return
        row_w = len(nids) * NODE_W + (len(nids) - 1) * H_GAP
        sx = center_x - row_w / 2 + NODE_W / 2
        for i, nid in enumerate(nids):
            nodes[nid]["x"] = sx + i * (NODE_W + H_GAP)
            nodes[nid]["y"] = y

    y1 = ROW_H
    place_group_under(you_children, union_you_x, y1)
    place_group_under(sib_children, union_sib_x, y1)

    g1_placed = set(you_children + sib_children)
    g1_others = [nid for nid in by_gen.get(1, []) if nid not in g1_placed]
    if g1_others:
        row_w = len(g1_others) * NODE_W + (len(g1_others) - 1) * H_GAP
        start_x = max(union_you_x, union_sib_x) + NODE_W + FAMILY_GAP
        for i, nid in enumerate(g1_others):
            nodes[nid]["x"] = start_x + i * (NODE_W + H_GAP)
            nodes[nid]["y"] = y1

    # ── PASS 3: Ancestors ────────────────────────────────────────────────────
    def nearest_child_x(nid, child_nids):
        best = None
        best_dist = None
        for child in child_nids:
            if "x" not in nodes[child]:
                continue
            cu = nodes[child].get("uid")
            nu = nodes[nid].get("uid")
            if nu and cu and is_parent_edge(nu, cu):
                d = abs(nodes[nid].get("x", 0) - nodes[child]["x"])
                if best_dist is None or d < best_dist:
                    best = child
                    best_dist = d
        if best:
            return nodes[best]["x"]
        return None

    for gen_level in sorted([g for g in by_gen if g < 0], reverse=True):
        nids = by_gen[gen_level]
        y = gen_level * ROW_H
        couples = [
            ac for ac in ancestor_couples
            if ac["gen"] == gen_level and not ac.get("isSibPil")
        ]
        couple_nids = {x for ac in couples for x in (ac["nid_a"], ac["nid_b"])}
        placed = set()

        # Sibling in-law parents are placed above the exact spouse they belong to.
        if gen_level == -1:
            for ac in [x for x in ancestor_couples if x["gen"] == -1 and x.get("isSibPil")]:
                a, b = ac["nid_a"], ac["nid_b"]
                child = ac.get("child_nid")
                if not child or child not in nodes:
                    continue
                child_x = nodes[child]["x"]
                group_w = unit_width([a, b])
                start_x = child_x - group_w / 2 + NODE_W / 2
                for j, nid in enumerate([a, b]):
                    nodes[nid]["x"] = start_x + j * (NODE_W + COUPLE_GAP)
                    nodes[nid]["y"] = y
                    placed.add(nid)

        units = [[ac["nid_a"], ac["nid_b"]] for ac in couples]
        singles = [
            [nid] for nid in nids
            if nid not in couple_nids and nid not in placed
        ]

        def unit_sort_key(unit):
            if len(unit) == 1:
                tx = nearest_child_x(unit[0], by_gen.get(gen_level + 1, []))
                return tx if tx is not None else 999999
            return sum(nodes[x].get("x", 0) for x in unit) / len(unit)

        units.extend(singles)
        units.sort(key=unit_sort_key)

        # Parent generation contains two different structural groups:
        #   1) true ancestors of the current user (Father/Mother)
        #   2) Father's/Mother's siblings and their spouses.
        # Keep the second group on the same generation row but outside the
        # parent union so they can be connected as side relatives in the SVG.
        SIDE_RELATIONS = {
            "Paternal Uncle", "Elder Paternal Uncle", "Paternal Aunt",
            "Paternal Aunt's Husband", "Paternal Uncle's Wife",
            "Maternal Uncle", "Maternal Aunt",
            "Maternal Uncle's Wife", "Maternal Aunt's Husband",
        }

        def is_side_unit(unit):
            return any(nodes[nid].get("relation") in SIDE_RELATIONS for nid in unit)

        side_units = [unit for unit in units if is_side_unit(unit)]
        main_units = [unit for unit in units if not is_side_unit(unit)]

        # Lay the actual parent family centrally.
        main_total_w = (
            sum(unit_width(x) for x in main_units)
            + max(0, len(main_units) - 1) * H_GAP
        )
        cx = -(main_total_w / 2) + NODE_W / 2
        for unit in main_units:
            for j, nid in enumerate(unit):
                nodes[nid]["x"] = cx + j * (NODE_W + COUPLE_GAP)
                nodes[nid]["y"] = y
                placed.add(nid)
            cx += unit_width(unit) + H_GAP

        # Put parent-side relatives alternately outside the central parent
        # family. Their relationship is drawn separately by the JS edge layer.
        left_x = -(main_total_w / 2) - FAMILY_GAP - NODE_W / 2
        right_x = (main_total_w / 2) + FAMILY_GAP + NODE_W / 2
        left_count = right_count = 0
        for idx, unit in enumerate(side_units):
            uw = unit_width(unit)
            if idx % 2 == 0:
                x0 = left_x - uw / 2 + NODE_W / 2
                left_x -= uw + FAMILY_GAP
            else:
                x0 = right_x - uw / 2 + NODE_W / 2
                right_x += uw + FAMILY_GAP
            for j, nid in enumerate(unit):
                nodes[nid]["x"] = x0 + j * (NODE_W + COUPLE_GAP)
                nodes[nid]["y"] = y
                placed.add(nid)

    # ── PASS 4: Descendant rows +2/+3 ─────────────────────────────────────────
    for gen, nids in by_gen.items():
        if gen <= 1:
            continue
        row_w = len(nids) * NODE_W + max(0, len(nids) - 1) * H_GAP
        start_x = -(row_w / 2) + NODE_W / 2
        y = gen * ROW_H
        for i, nid in enumerate(nids):
            nodes[nid]["x"] = start_x + i * (NODE_W + H_GAP)
            nodes[nid]["y"] = y

    # ── Metadata consumed by the existing JS edge renderer ───────────────────
    nodes[self_id]["_unionYou"] = {"x": union_you_x, "y": y0}
    nodes[self_id]["_unionSib"] = {"x": union_sib_x, "y": y0}
    nodes[self_id]["_siblingIds"] = sibling_ids_all
    nodes[self_id]["_youChildren"] = you_children
    nodes[self_id]["_sibChildren"] = sib_children
    nodes[self_id]["_siblingCouples"] = sibling_couples

    # Explicit graph edges for the renderer. These are the only edges allowed
    # to define an ancestor -> child branch; relation labels are not enough.
    nodes[self_id]["_parentEdges"] = [
        [pid, cid]
        for pid, pn in nodes.items()
        for cid, cn in nodes.items()
        if pid != cid
        and pn.get("uid") is not None
        and cn.get("uid") is not None
        and is_parent_edge(pn["uid"], cn["uid"])
    ]

    nodes[self_id]["_ancestorCouples"] = [
        {
            "nid_a": ac["nid_a"],
            "nid_b": ac["nid_b"],
            "gen": ac["gen"],
            "child_nid": ac.get("child_nid"),
            "child_nids": ac.get("child_nids", []),
            "isSibPil": ac.get("isSibPil", False),
        }
        for ac in ancestor_couples
    ]

    return nodes, self_id

def _build_family_graph(uid, max_hops=5):
    """Build a relationship graph from real family_links edges.

    This is intentionally independent of the legacy tree layout code.
    Relationships are facts (edges); generation/position is derived only
    for visualization.
    """
    root_id = int(uid)

    spouse_rels = {"Husband", "Wife", "Partner"}
    child_rels = {"Son", "Daughter", "Stepson", "Stepdaughter"}
    parent_rels = {"Father", "Mother", "Stepfather", "Stepmother"}

    people = {}
    raw_edges = []
    seen_edge_keys = set()
    frontier = {root_id}
    seen_owners = set()

    # Expand only through actual family_links records. No relation-name
    # buckets are used to invent edges.
    for _ in range(max_hops):
        frontier = frontier - seen_owners
        if not frontier:
            break

        rows = q_all(
            """
            SELECT fl.*,
                   u.full_name AS linked_name,
                   u.dynasty_name AS linked_dynasty,
                   u.profile_photo AS linked_photo,
                   u.dob AS linked_dob,
                   u.gender AS linked_gender,
                   u.current_city AS linked_city,
                   u.occupation AS linked_occ
            FROM family_links fl
            LEFT JOIN users u ON u.id = fl.member_id
            WHERE fl.user_id = ANY(%s)
              AND (fl.member_id IS NOT NULL OR fl.user_id = %s)
            ORDER BY fl.id
            """,
            (list(frontier), root_id)
        )
        seen_owners.update(frontier)

        next_frontier = set()
        for row in rows:
            owner = row.get("user_id")
            if owner is None:
                continue
            owner = int(owner)
            # Registered members use their real user ID. Manual/unregistered
            # links have no member_id, so use the family_link row ID as a
            # stable local graph-node ID. This lets them appear in the tree
            # without pretending they are registered users.
            target_raw = row.get("member_id")
            target = int(target_raw) if target_raw is not None else f"manual:{int(row['id'])}"
            rel = normalize_relation(row.get("relation", ""))
            if not rel or owner == target:
                continue
            if target not in people:
                people[target] = {
                    "uid": target,
                    "name": row.get("linked_name") or row.get("member_name") or "Unknown",
                    "dynasty": row.get("linked_dynasty") or "",
                    "photo": row.get("linked_photo") or "",
                    "dob": row.get("linked_dob"),
                    "gender": row.get("linked_gender") or "",
                    "city": row.get("linked_city") or "",
                    "occupation": row.get("linked_occ") or "",
                }

            ek = (owner, target, rel)
            if ek not in seen_edge_keys:
                raw_edges.append({
                    "source": owner,
                    "target": target,
                    "relation": rel,
                })
                seen_edge_keys.add(ek)

            # Only registered users can be traversed recursively. A manual
            # node is a leaf until it is linked to a registered account.
            if isinstance(target, int) and target not in seen_owners:
                next_frontier.add(target)

        frontier = next_frontier

    # Add the root user.
    root_rows = q_all(
        """
        SELECT id, full_name, dynasty_name, profile_photo, dob, gender,
               current_city, occupation
        FROM users
        WHERE id = %s
        """,
        (root_id,)
    )
    if root_rows:
        ru = root_rows[0]
        people[root_id] = {
            "uid": root_id,
            "name": ru.get("full_name") or "You",
            "dynasty": ru.get("dynasty_name") or "",
            "photo": ru.get("profile_photo") or "",
            "dob": ru.get("dob"),
            "gender": ru.get("gender") or "",
            "city": ru.get("current_city") or "",
            "occupation": ru.get("occupation") or "",
        }

    if not people:
        return {}, []

    # Convert raw relation records into canonical graph edges.
    # Parent edges always point parent -> child.
    edges = []
    edge_keys = set()

    def add_edge(source, target, kind, label):
        if source == target:
            return
        if kind in {"spouse", "sibling", "relative"}:
            key = (kind, *sorted((str(source), str(target))))
        else:
            key = (kind, source, target)
        if key in edge_keys:
            return
        edge_keys.add(key)
        edges.append({
            "source": source,
            "target": target,
            "kind": kind,
            "label": label,
        })

    for e in raw_edges:
        rel = e["relation"]
        a, b = e["source"], e["target"]

        if rel in spouse_rels:
            add_edge(a, b, "spouse", rel)
        elif rel in child_rels:
            add_edge(a, b, "parent", rel)
        elif rel in parent_rels:
            add_edge(b, a, "parent", rel)
        elif rel in {"Brother", "Sister", "Stepbrother", "Stepsister"}:
            add_edge(a, b, "sibling", rel)
        else:
            add_edge(a, b, "relative", rel)

    # If two people have the same recorded parent, they are siblings even when
    # no explicit Brother/Sister link was stored between them. This is derived
    # from real parent facts; it does not invent a new person or parent.
    parent_to_children = {}
    for e in edges:
        if e["kind"] == "parent":
            parent_to_children.setdefault(e["source"], set()).add(e["target"])
    for child_ids in parent_to_children.values():
        child_ids = list(child_ids)
        for i in range(len(child_ids)):
            for j in range(i + 1, len(child_ids)):
                add_edge(child_ids[i], child_ids[j], "sibling", "Shared parent")

    # Direct relationship labels are authoritative for the current user.
    direct = {}
    for e in raw_edges:
        if e["source"] == root_id:
            direct[e["target"]] = e["relation"]

    relation_labels = {root_id: "You"}
    relation_labels.update(direct)

    # Propagate useful human-readable labels through real graph edges.
    # This is display metadata only; it never creates an edge.
    changed = True
    while changed:
        changed = False
        for e in raw_edges:
            a, b, rel = e["source"], e["target"], e["relation"]
            if a not in relation_labels:
                continue
            base = relation_labels[a]
            candidate = None

            if rel in spouse_rels:
                spouse_map = {
                    "Father": "Mother",
                    "Mother": "Father",
                    "Paternal Uncle": "Paternal Uncle's Wife",
                    "Paternal Aunt": "Paternal Aunt's Husband",
                    "Maternal Uncle": "Maternal Uncle's Wife",
                    "Maternal Aunt": "Maternal Aunt's Husband",
                    "Son": "Son's Wife",
                    "Daughter": "Daughter's Husband",
                }
                candidate = spouse_map.get(base)
            elif rel in {"Brother", "Stepbrother"}:
                sibling_map = {
                    "Father": "Paternal Uncle",
                    "Mother": "Maternal Uncle",
                    "Paternal Uncle": "Paternal Uncle",
                    "Paternal Aunt": "Paternal Uncle",
                }
                candidate = sibling_map.get(base)
            elif rel in {"Sister", "Stepsister"}:
                sibling_map = {
                    "Father": "Paternal Aunt",
                    "Mother": "Maternal Aunt",
                    "Paternal Uncle": "Paternal Aunt",
                    "Paternal Aunt": "Paternal Aunt",
                }
                candidate = sibling_map.get(base)
            elif rel in {"Son", "Daughter"}:
                if base in {"Father", "Mother"}:
                    candidate = "Brother" if rel == "Son" else "Sister"
                elif base in {"Paternal Uncle", "Elder Paternal Uncle", "Paternal Aunt",
                              "Maternal Uncle", "Maternal Aunt"}:
                    candidate = "Cousin"
                elif base in {"Brother", "Sister"}:
                    candidate = "Nephew" if rel == "Son" else "Niece"
                elif base in {"Son", "Daughter"}:
                    candidate = "Grandson" if rel == "Son" else "Granddaughter"
            elif rel in {"Father", "Mother"} and base in {"Father", "Mother"}:
                side = "Paternal" if base == "Father" else "Maternal"
                candidate = side + (" Grandfather" if rel == "Father" else " Grandmother")
            if candidate and b not in relation_labels:
                relation_labels[b] = candidate
                changed = True

        # Also propagate labels backwards over parent edges.
        for e in edges:
            if e["kind"] != "parent":
                continue
            p, ch = e["source"], e["target"]
            if ch in relation_labels and p not in relation_labels:
                base = relation_labels[ch]
                if base in {"You", "Son", "Daughter", "Child"}:
                    relation_labels[p] = "Parent"
                    changed = True

    # Compute visualization levels from actual parent/spouse/sibling edges.
    levels = {root_id: 0}
    queue = [root_id]
    adjacency = {}

    def connect(a, b, delta):
        adjacency.setdefault(a, []).append((b, delta))

    # A grandparent spans two generations. Only explicit links determine depth.
    for e in raw_edges:
        delta = RELATION_GEN.get(e["relation"], 0)
        connect(e["source"], e["target"], delta)
        connect(e["target"], e["source"], -delta)

    while queue:
        cur = queue.pop(0)
        for nxt, delta in adjacency.get(cur, []):
            candidate = levels[cur] + delta
            if nxt not in levels:
                levels[nxt] = candidate
                queue.append(nxt)

    # Normalize any disconnected-but-discovered component to the root level.
    for pid in people:
        levels.setdefault(pid, 0)

    nodes = []
    for pid, person in people.items():
        rel = relation_labels.get(pid, direct.get(pid, "Family Member"))
        if pid == root_id:
            rel = "You"

        age = None
        try:
            if person.get("dob"):
                age = calc_age(ensure_dob(person["dob"]))
        except Exception:
            age = None

        nodes.append({
            "id": pid,
            "label": person["name"],
            "relation": rel,
            "level": levels.get(pid, 0),
            "age": age,
            "photo": person.get("photo", ""),
            "city": person.get("city", ""),
            "occupation": person.get("occupation", ""),
            "isSelf": pid == root_id,
        })

    return nodes, edges


def _family_tree_tab(uid):
    nodes, edges = _build_family_graph(uid)
    if not nodes:
        st.markdown('<div class="msg-info">No family data. Add family links first.</div>', unsafe_allow_html=True)
        return

    col_t2, col_t3 = st.columns([1, 1])
    with col_t2:
        zoom = st.slider("Zoom %", 40, 180, st.session_state.tree_zoom, step=10,
            key="tree_zoom_sl_new")
        st.session_state.tree_zoom = zoom
    with col_t3:
        show_photos = st.toggle("Show Photos", value=True, key="tree_photos_new")

    # Convert graph IDs to strings for the browser.
    node_items = []
    for n in nodes:
        node_items.append({
            "id": str(n["id"]),
            "label": n["label"],
            "relation": n["relation"],
            "level": n["level"],
            "age": n["age"],
            "photo": n["photo"] if show_photos else "",
            "city": n["city"],
            "occupation": n["occupation"],
            "self": n["isSelf"],
        })

    edge_items = []
    for e in edges:
        edge_items.append({
            "id": f'{e["kind"]}_{e["source"]}_{e["target"]}',
            "from": str(e["source"]),
            "to": str(e["target"]),
            "kind": e["kind"],
            "label": e["label"],
            "arrows": "to" if e["kind"] == "parent" else "",
        })

    nodes_json = json.dumps(node_items, ensure_ascii=False).replace("<", r"\u003c")
    edges_json = json.dumps(edge_items, ensure_ascii=False).replace("<", r"\u003c")
    zoom_val = zoom / 100.0
    photos_js = "true" if show_photos else "false"

    tree_html = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<script src="https://unpkg.com/vis-network@9.1.9/standalone/umd/vis-network.min.js"></script>
<style>
*{box-sizing:border-box}
html,body{width:100%;height:100%;margin:0;background:#FAF7F2;overflow:hidden;
  font-family:Arial,sans-serif}
#graph{width:100%;height:100%}
#hint{position:absolute;bottom:10px;left:50%;transform:translateX(-50%);
  background:rgba(255,252,247,.95);padding:7px 13px;border-radius:8px;
  color:#8b7b68;font-size:11px;pointer-events:none}
#tip{position:fixed;display:none;z-index:20;background:white;border:1px solid #C9A84C;
  border-radius:10px;padding:10px 13px;min-width:170px;max-width:240px;
  box-shadow:0 5px 20px rgba(0,0,0,.15);pointer-events:none}
.tiprel{font-size:9px;font-weight:700;letter-spacing:1px;text-transform:uppercase;color:#9b7830}
.tipname{font-size:14px;font-weight:700;color:#3D2314;margin:3px 0}
.tiprow{font-size:10px;color:#6B7280;line-height:1.5}
</style>
</head>
<body>
<div id="graph"></div>
<div id="hint">Drag to pan · Scroll to zoom · Click a person for details</div>
<div id="tip"></div>
<script>
const rawNodes = __NODES__;
const rawEdges = __EDGES__;
const showPhotos = __PHOTOS__;
const zoom = __ZOOM__;

const palette = {
  self:'#C9A84C',
  parent:'#356AE6',
  child:'#159B68',
  ancestor:'#5B36D6',
  family:'#356AE6'
};

function levelColor(level, self){
  if(self) return palette.self;
  if(level < -1) return palette.ancestor;
  if(level < 0) return palette.parent;
  if(level > 0) return palette.child;
  return palette.family;
}

const visNodes = new vis.DataSet(rawNodes.map(n => {
  const border = levelColor(n.level, n.self);
  const title = n.relation || 'Family Member';
  return {
    id:n.id,
    label:n.label + "\\n" + title.toUpperCase(),
    level:n.level,
    shape:showPhotos && n.photo ? 'circularImage' : 'box',
    image:showPhotos && n.photo ? n.photo : undefined,
    size:30,
    margin:{top:11,right:13,bottom:11,left:13},
    widthConstraint:{minimum:175,maximum:205},
    heightConstraint:{minimum:70},
    font:{
      face:'Arial',
      size:12,
      color:'#3D2314',
      multi:true
    },
    color:{
      background:n.self ? '#FFFDF4' : '#FFFFFF',
      border:border,
      highlight:{background:'#FFFDF4',border:'#C9A84C'},
      hover:{background:'#FFFFFF',border:'#C9A84C'}
    },
    borderWidth:n.self ? 2.5 : 1.5,
    shadow:{enabled:true,size:8,x:0,y:2},
    fixed:false
  };
}));

const visEdges = new vis.DataSet(rawEdges.map(e => {
  if(e.kind === 'spouse'){
    return {
      id:e.id, from:e.from, to:e.to,
      color:{color:'#C9A84C',highlight:'#A47C21'},
      width:2,
      dashes:false,
      arrows:'',
      smooth:{type:'curvedCW',roundness:0.12},
      label:'spouse',
      font:{size:8,color:'#A47C21',background:'#FAF7F2'}
    };
  }
  if(e.kind === 'relative'){
    return {
      id:e.id, from:e.from, to:e.to, label:e.label,
      color:{color:'#9275BC'}, dashes:[3,5], arrows:'',
      font:{size:10,background:'#FAF7F2'}
    };
  }
  if(e.kind === 'sibling'){
    return {
      id:e.id, from:e.from, to:e.to,
      color:{color:'#9CA3AF',highlight:'#6B7280'},
      width:1.5,
      dashes:[5,5],
      arrows:'',
      smooth:{type:'curvedCW',roundness:0.12}
    };
  }
  return {
    id:e.id, from:e.from, to:e.to,
    color:{color:'#6B78E8',highlight:'#4352C8'},
    width:2,
    arrows:{to:{enabled:true,scaleFactor:0.65}},
    smooth:{type:'cubicBezier',forceDirection:'vertical',roundness:0.35},
    label:'',
    font:{size:8,color:'#6B78E8',background:'#FAF7F2'}
  };
}));

const container = document.getElementById('graph');
const network = new vis.Network(container,{nodes:visNodes,edges:visEdges},{
  autoResize:true,
  layout:{
    hierarchical:{
      enabled:true,
      direction:'UD',
      sortMethod:'directed',
      levelSeparation:145,
      nodeSpacing:230,
      treeSpacing:260,
      blockShifting:true,
      edgeMinimization:true,
      parentCentralization:true
    }
  },
  physics:false,
  interaction:{
    hover:true,
    dragNodes:true,
    dragView:true,
    zoomView:true,
    navigationButtons:false,
    keyboard:true
  },
  nodes:{chosen:true},
  edges:{selectionWidth:2},
  manipulation:{enabled:false}
});

network.once('afterDrawing',()=>{
  network.moveTo({scale:zoom,animation:false});
});

const tip=document.getElementById('tip');
network.on('hoverNode',params=>{
  const n=rawNodes.find(x=>x.id===String(params.node));
  if(!n)return;
  tip.innerHTML =
    '<div class="tiprel">'+escapeHtml(n.relation||'Family Member')+'</div>'+
    '<div class="tipname">'+escapeHtml(n.label)+'</div>'+
    (n.age!=null?'<div class="tiprow">Age '+n.age+'</div>':'')+
    (n.city?'<div class="tiprow">'+escapeHtml(n.city)+'</div>':'')+
    (n.occupation?'<div class="tiprow">'+escapeHtml(n.occupation)+'</div>':'');
  tip.style.display='block';
});
network.on('blurNode',()=>tip.style.display='none');
network.on('mousemove',p=>{
  if(tip.style.display==='block'){
    tip.style.left=(p.event.center ? p.event.center.x+14 : 14)+'px';
    tip.style.top=(p.event.center ? p.event.center.y+14 : 14)+'px';
  }
});
network.on('click',params=>{
  if(params.nodes && params.nodes.length){
    const n=rawNodes.find(x=>x.id===String(params.nodes[0]));
    if(n){
      tip.innerHTML =
        '<div class="tiprel">'+escapeHtml(n.relation||'Family Member')+'</div>'+
        '<div class="tipname">'+escapeHtml(n.label)+'</div>'+
        (n.age!=null?'<div class="tiprow">Age '+n.age+'</div>':'')+
        (n.city?'<div class="tiprow">'+escapeHtml(n.city)+'</div>':'')+
        (n.occupation?'<div class="tiprow">'+escapeHtml(n.occupation)+'</div>':'');
      tip.style.display='block';
      tip.style.left='20px';
      tip.style.top='20px';
    }
  }
});
function escapeHtml(v){
  return String(v??'').replace(/[&<>"']/g,m=>({
    '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'
  }[m]));
}
</script>
</body>
</html>"""

    values = {"NODES": nodes_json, "EDGES": edges_json,
              "ZOOM": str(zoom_val), "PHOTOS": photos_js}
    tree_html = re.sub(r"__(NODES|EDGES|ZOOM|PHOTOS)__",
                       lambda match: values[match.group(1)], tree_html)

    components.html(tree_html, height=720, scrolling=False)


def _dynasty_search_tab(uid):
    if st.session_state.viewed_profile:
        vp      = st.session_state.viewed_profile
        vp_dob  = ensure_dob(vp["dob"])
        vp_age  = calc_age(vp_dob)
        vp_init = "".join(p[0].upper() for p in vp["full_name"].split()[:2])
        # ── Build the entire modal as one self-contained HTML block ──────────
        _vp_avatar   = avatar_html(vp.get("profile_photo") or None, vp_init, 86)
        _vp_gen_badge = f'<span class="badge badge-gold">🏰 {_esc(vp["dynasty_name"])}</span> <span class="badge badge-green">{_infer_generation(vp_age)}</span>'
        _detail_rows = [
            ("Date of Birth", vp_dob.strftime("%d %B %Y") if vp.get("privacy_dob", True) else "Hidden"),
            ("Age",           f"{vp_age} years"),
            ("Gender",        vp.get("gender") or "—"),
            ("Birth City",    vp.get("birth_city") or "—"),
            ("Current City",  vp.get("current_city") or "—" if vp.get("privacy_city", True) else "Hidden"),
            ("Occupation",    vp.get("occupation") or "—" if vp.get("privacy_occ", True) else "Hidden"),
        ]
        _detail_html = "".join(
            f'<div style="flex:1 1 45%;min-width:140px;">'
            f'<div class="profile-detail-key">{k}</div>'
            f'<div style="font-size:.88rem;font-weight:500;margin-bottom:.65rem;">{_esc(str(v))}</div>'
            f'</div>'
            for k, v in _detail_rows
        )
        vp_links = get_links(vp["id"])
        _family_html = ""
        if vp_links:
            _badges = "".join(
                f'<span class="badge badge-green">{_esc(lk["relation"])}: {_esc(lk.get("linked_name") or lk["member_name"])}</span>'
                for lk in vp_links[:6]
            )
            _family_html = f'<hr class="fancy-divider"><div style="font-size:.76rem;text-transform:uppercase;letter-spacing:1.2px;color:var(--mist);margin-bottom:.4rem;">Known Family</div>{_badges}'

        st.markdown(f"""
        <div class="profile-modal">
            <div style="display:flex;align-items:center;gap:1.2rem;margin-bottom:.9rem;">
                {_vp_avatar}
                <div>
                    <div style="font-family:'Cormorant Garamond',serif;font-size:1.35rem;font-weight:700;color:var(--bark);">{_esc(vp["full_name"])}</div>
                    <div style="margin-top:.35rem;">{_vp_gen_badge}</div>
                </div>
            </div>
            <hr class="fancy-divider">
            <div style="display:flex;flex-wrap:wrap;gap:.3rem 1.5rem;">
                {_detail_html}
            </div>
            {_family_html}
        </div>
        <hr class="fancy-divider">
        """, unsafe_allow_html=True)
        b1, b2 = st.columns(2)
        with b1:
            if st.button("✕ Close", key="close_profile"):
                st.session_state.viewed_profile = None; st.rerun()
        with b2:
            if st.button("👤 Full Profile", key="open_full_profile", type="primary"):
                st.session_state.dp_target_uid = vp["id"]
                st.session_state.viewed_profile = None
                st.session_state.active_tab = 0
                st.rerun()

    st.markdown('<div class="search-hero"><div class="search-hero-title">🔍 Dynasty Search</div></div>', unsafe_allow_html=True)
    q = st.text_input("Dynasty name, member name, or city", value=st.session_state.ds_query,
        placeholder="Search your Dynasty", key="ds_q_input", label_visibility="collapsed")
    st.session_state.ds_query = q

    st.markdown('<div style="font-size:.73rem;text-transform:uppercase;letter-spacing:1.2px;color:var(--mist);margin-bottom:.5rem;">🎛️ Filters</div>', unsafe_allow_html=True)
    fc1, fc2, fc3, fc4, fc5 = st.columns([1.5, 1.5, 1.5, 1, 1])
    with fc1:
        gen_opts = ["All", "Gen Z (< 18)", "Millennial (18–34)", "Gen X (35–54)", "Boomer (55–74)", "Senior (75+)"]
        st.session_state.ds_gen = st.selectbox("Generation", gen_opts,
            index=gen_opts.index(st.session_state.ds_gen) if st.session_state.ds_gen in gen_opts else 0,
            key="ds_gen_sel", label_visibility="collapsed")
    with fc2:
        st.session_state.ds_city = st.text_input("City", value=st.session_state.ds_city,
            placeholder="Filter by city…", key="ds_city_inp", label_visibility="collapsed")
    with fc3:
        st.session_state.ds_occ = st.text_input("Occupation", value=st.session_state.ds_occ,
            placeholder="Filter by occupation…", key="ds_occ_inp", label_visibility="collapsed")
    with fc4:
        gnd = ["All", "Male", "Female", "Other"]
        st.session_state.ds_gender = st.selectbox("Gender", gnd,
            index=gnd.index(st.session_state.ds_gender) if st.session_state.ds_gender in gnd else 0,
            key="ds_gender_sel", label_visibility="collapsed")
    with fc5:
        if st.button("Clear Filters", key="ds_clear", use_container_width=True):
            st.session_state.ds_query = ""; st.session_state.ds_gen = "All"
            st.session_state.ds_city = ""; st.session_state.ds_occ = ""; st.session_state.ds_gender = "All"
            st.rerun()

    base_sql = "SELECT * FROM users WHERE id != %s"
    params = [uid]
    if q:
        base_sql += " AND (full_name ILIKE %s OR dynasty_name ILIKE %s OR current_city ILIKE %s OR birth_city ILIKE %s)"
        params += [f"%{q}%"] * 4
    if st.session_state.ds_city:
        base_sql += " AND (current_city ILIKE %s OR birth_city ILIKE %s)"
        params += [f"%{st.session_state.ds_city}%"] * 2
    if st.session_state.ds_occ:
        base_sql += " AND occupation ILIKE %s"
        params.append(f"%{st.session_state.ds_occ}%")
    if st.session_state.ds_gender != "All":
        base_sql += " AND gender = %s"
        params.append(st.session_state.ds_gender)
    base_sql += " ORDER BY dynasty_name, full_name LIMIT 60"
    results = q_all(base_sql, tuple(params))

    def age_in_gen(age, gen):
        if gen == "All": return True
        if gen == "Gen Z (< 18)":      return age < 18
        if gen == "Millennial (18–34)": return 18 <= age <= 34
        if gen == "Gen X (35–54)":      return 35 <= age <= 54
        if gen == "Boomer (55–74)":     return 55 <= age <= 74
        if gen == "Senior (75+)":       return age >= 75
        return True

    filtered = []
    for r in results:
        dob_r = ensure_dob(r["dob"]); age_r = calc_age(dob_r)
        if age_in_gen(age_r, st.session_state.ds_gen): filtered.append((r, dob_r, age_r))

    n = len(filtered)
    rc1, rc2 = st.columns([3, 1])
    with rc1:
        st.markdown(f'<div style="font-size:.83rem;color:var(--mist);margin-bottom:.45rem;">{"No results." if n==0 else f"{n} member{"s" if n!=1 else ""} found"}</div>', unsafe_allow_html=True)
    with rc2:
        vw1, vw2 = st.columns(2)
        with vw1:
            if st.button("⊞", key="view_grid", use_container_width=True,
                         type="primary" if st.session_state.search_view == "grid" else "secondary"):
                st.session_state.search_view = "grid"; st.rerun()
        with vw2:
            if st.button("☰", key="view_list", use_container_width=True,
                         type="primary" if st.session_state.search_view == "list" else "secondary"):
                st.session_state.search_view = "list"; st.rerun()

    if n == 0:
        st.markdown('<div class="msg-info">Try a different name, city or clear filters.</div>', unsafe_allow_html=True)
        return

    if st.session_state.search_view == "grid":
        cols = st.columns(3)
        for idx, (r, dob_r, age_r) in enumerate(filtered):
            r_init      = "".join(p[0].upper() for p in r["full_name"].split()[:2])
            r_avatar    = avatar_html(r.get("profile_photo") or None, r_init, 54)
            city_badge  = f'<span class="badge badge-green">{_esc(r["current_city"])}</span>' if r.get("current_city") else '<span class="badge badge-gold">—</span>'
            with cols[idx % 3]:
                st.markdown(f"""
                <div class="member-card">
                    <div style="display:flex;justify-content:center;">{r_avatar}</div>
                    <div class="member-card-name">{_esc(r['full_name'])}</div>
                    <div class="member-card-dynasty">&#127968; {_esc(r['dynasty_name'])}</div>
                    <div style="display:flex;flex-wrap:wrap;justify-content:center;gap:.22rem;margin-top:.45rem;">
                        <span class="badge badge-gold">{_infer_generation(age_r)}</span>
                        {city_badge}
                    </div>
                </div>""", unsafe_allow_html=True)
                if st.button("View Profile", key=f"vp_{r['id']}", use_container_width=True):
                    st.session_state.viewed_profile = dict(r); st.rerun()
    else:
        for r, dob_r, age_r in filtered:
            r_init   = "".join(p[0].upper() for p in r["full_name"].split()[:2])
            r_avatar = avatar_html(r.get("profile_photo") or None, r_init, 42)
            city_str = f" · {_esc(r['current_city'])}" if r.get('current_city') else " · —"
            lc1, lc2 = st.columns([5, 1])
            with lc1:
                st.markdown(f"""
                <div class="member-list-row">
                    {r_avatar}
                    <div><div class="member-list-name">{_esc(r['full_name'])}</div>
                    <div class="member-list-meta">&#127968; {_esc(r['dynasty_name'])} · Age {age_r}{city_str} · {_infer_generation(age_r)}</div></div>
                </div>""", unsafe_allow_html=True)
            with lc2:
                if st.button("View", key=f"vlp_{r['id']}", use_container_width=True):
                    st.session_state.viewed_profile = dict(r); st.rerun()

# ══════════════════════════════════════════════════════════════════════════════
# 3.1  FAMILY ALBUM
# ══════════════════════════════════════════════════════════════════════════════
def _family_album_tab(uid, dynasty):
    if st.session_state.current_album_id:
        _album_detail_view(uid, dynasty)
        return

    st.markdown('<div style="font-family:\'Cormorant Garamond\',serif;font-size:1.55rem;font-weight:700;color:var(--bark);margin-bottom:.8rem;">📸 Family Album</div>', unsafe_allow_html=True)

    albums = q_all("""
        SELECT a.*, u.full_name as creator_name,
               COUNT(m.id) as media_count
        FROM family_albums a
        LEFT JOIN users u ON u.id = a.user_id
        LEFT JOIN album_media m ON m.album_id = a.id
        WHERE a.user_id = %s OR (a.dynasty_name = %s AND a.privacy = 'dynasty')
        GROUP BY a.id, u.full_name
        ORDER BY a.created_at DESC
    """, (uid, dynasty))

    col_a, col_b = st.columns([3, 1])
    with col_b:
        if st.button("➕ New Album", type="primary", use_container_width=True, key="new_album_btn"):
            st.session_state["_album_creating"] = True

    if st.session_state.get("_album_creating"):
        with st.expander("📁 Create New Album", expanded=True):
            al_title = st.text_input("Album Title *", placeholder="", key="al_title")
            al_desc  = st.text_area("Description", placeholder="", key="al_desc", max_chars=300)
            al_priv  = st.selectbox("Visibility", ["dynasty", "private"], key="al_priv",
                format_func=lambda x: "🏰 Dynasty (shared with family)" if x == "dynasty" else "🔒 Private (only me)")
            al_cover_file = st.file_uploader("Cover Photo (optional)", type=["jpg","jpeg","png","webp"], key="al_cover")
            c1, c2 = st.columns(2)
            with c1:
                if st.button("Cancel", key="al_cancel"):
                    st.session_state["_album_creating"] = False; st.rerun()
            with c2:
                if st.button("Create Album", type="primary", key="al_create"):
                    if not al_title.strip():
                        set_msg("Album title required.", "error")
                    else:
                        cover_data = ""
                        if al_cover_file:
                            cd, err = process_photo_rect(al_cover_file, 600, 400)
                            if err: set_msg(err, "error")
                            else: cover_data = cd
                        q_exec("""INSERT INTO family_albums(user_id,dynasty_name,title,description,cover_photo,privacy)
                                  VALUES(%s,%s,%s,%s,%s,%s)""",
                               (uid, dynasty, al_title.strip(), al_desc.strip(), cover_data, al_priv))
                        set_msg(f"Album '{al_title}' created! 📸", "success")
                        st.session_state["_album_creating"] = False
                    st.rerun()

    show_msg()

    if not albums:
        st.markdown('<div class="msg-info">No albums yet. Create your first family album! 📷</div>', unsafe_allow_html=True)
        return

    cols = st.columns(min(len(albums), 4))
    for idx, alb in enumerate(albums):
        with cols[idx % min(len(albums), 4)]:
            priv_badge = "🏰" if alb["privacy"] == "dynasty" else "🔒"
            cover_html = (
                f'<img src="{alb["cover_photo"]}" class="album-cover" />'
                if alb.get("cover_photo")
                else '<div class="album-cover-placeholder">📁</div>'
            )
            st.markdown(f"""
            <div class="album-card">
                {cover_html}
                <div class="album-info">
                    <div class="album-title">{_esc(alb['title'])}</div>
                    <div class="album-meta">{priv_badge} · {alb['media_count']} photos · by {_esc(alb['creator_name'])}</div>
                </div>
            </div>""", unsafe_allow_html=True)
            if st.button("Open", key=f"open_al_{alb['id']}", use_container_width=True):
                st.session_state.current_album_id = alb["id"]
                st.session_state.album_view = "grid"
                st.session_state.slideshow_idx = 0
                st.rerun()


def _album_detail_view(uid, dynasty):
    alb_id = st.session_state.current_album_id
    alb = q_one("SELECT a.*, u.full_name as creator_name FROM family_albums a LEFT JOIN users u ON u.id=a.user_id WHERE a.id=%s", (alb_id,))
    if not alb:
        set_msg("Album not found.", "error"); st.session_state.current_album_id = None; st.rerun()

    media = q_all("""
        SELECT m.*, u.full_name as uploader_name FROM album_media m
        LEFT JOIN users u ON u.id = m.user_id
        WHERE m.album_id = %s ORDER BY m.taken_on DESC NULLS LAST, m.created_at DESC
    """, (alb_id,))

    col_back, col_title, col_acts = st.columns([1, 3, 2])
    with col_back:
        if st.button("← Albums", key="back_to_albums"):
            st.session_state.current_album_id = None; st.rerun()
    with col_title:
        st.markdown(f'<div style="font-family:\'Cormorant Garamond\',serif;font-size:1.4rem;font-weight:700;color:var(--bark);">{_esc(alb["title"])}</div>', unsafe_allow_html=True)
        st.markdown(f'<div style="font-size:.76rem;color:var(--mist);">{_esc(alb.get("description",""))}</div>', unsafe_allow_html=True)
    with col_acts:
        vw_col1, vw_col2, vw_col3 = st.columns(3)
        with vw_col1:
            if st.button("⊞", key="av_grid", use_container_width=True,
                         type="primary" if st.session_state.album_view == "grid" else "secondary"):
                st.session_state.album_view = "grid"; st.rerun()
        with vw_col2:
            if st.button("▶", key="av_slide", use_container_width=True,
                         type="primary" if st.session_state.album_view == "slideshow" else "secondary"):
                st.session_state.album_view = "slideshow"; st.rerun()
        with vw_col3:
            if st.button("📅", key="av_timeline", use_container_width=True,
                         type="primary" if st.session_state.album_view == "timeline" else "secondary"):
                st.session_state.album_view = "timeline"; st.rerun()

    with st.expander("📤 Add Photos to Album"):
        uf_col1, uf_col2 = st.columns(2)
        with uf_col1:
            up_files = st.file_uploader("Choose photos", type=["jpg","jpeg","png","webp"],
                accept_multiple_files=True, key=f"up_photos_{alb_id}")
            up_caption  = st.text_input("Caption (all)", placeholder="", key=f"up_cap_{alb_id}")
            up_location = st.text_input("Location",      placeholder="", key=f"up_loc_{alb_id}")
        with uf_col2:
            up_tags    = st.text_input("Tags (comma separated)", placeholder="", key=f"up_tags_{alb_id}")
            up_date= st.date_input("Date Taken", value=date.today(), key=f"up_date_{alb_id}", format="DD/MM/YYYY")

        if st.button("Upload", type="primary", key=f"do_upload_{alb_id}"):
            if not up_files:
                set_msg("Select at least one photo.", "error")
            else:
                errors, count = [], 0
                for f in up_files:
                    pd, err = process_photo_rect(f)
                    if err: errors.append(err)
                    else:
                        q_exec("""INSERT INTO album_media(album_id,user_id,media_data,caption,location,tags,taken_on)
                                  VALUES(%s,%s,%s,%s,%s,%s,%s)""",
                               (alb_id, uid, pd, up_caption.strip(), up_location.strip(),
                                up_tags.strip(), up_date))
                        count += 1
                if count: set_msg(f"{count} photo(s) uploaded! 📸", "success")
                if errors: set_msg("; ".join(errors), "error")
            st.rerun()

    show_msg()

    if not media:
        st.markdown('<div class="msg-info">No photos yet. Upload the first one! 📷</div>', unsafe_allow_html=True)
        return

    if st.session_state.album_view == "grid":
        cols = st.columns(4)
        for idx, m in enumerate(media):
            with cols[idx % 4]:
                st.image(m["media_data"], use_container_width=True)
                if m.get("caption"):
                    st.caption(m["caption"])
                reactions = q_all("SELECT reaction, COUNT(*) as cnt FROM media_reactions WHERE media_id=%s GROUP BY reaction", (m["id"],))
                r_str = "  ".join(f'{r["reaction"]} {r["cnt"]}' for r in reactions) if reactions else ""
                if r_str:
                    st.markdown(f'<div style="font-size:.8rem;color:var(--mist);">{r_str}</div>', unsafe_allow_html=True)
                rc1, rc2 = st.columns(2)
                with rc1:
                    if st.button("❤️", key=f"react_{m['id']}", help="Like", use_container_width=True):
                        try:
                            q_exec("INSERT INTO media_reactions(media_id,user_id,reaction) VALUES(%s,%s,'❤️') ON CONFLICT DO NOTHING", (m["id"], uid))
                        except: pass
                        st.rerun()
                with rc2:
                    if alb["user_id"] == uid or m["user_id"] == uid:
                        if st.button("🗑️", key=f"del_media_{m['id']}", use_container_width=True):
                            q_exec("DELETE FROM album_media WHERE id=%s", (m["id"],))
                            set_msg("Photo removed.", "info"); st.rerun()

    elif st.session_state.album_view == "slideshow":
        idx = st.session_state.slideshow_idx % len(media)
        m   = media[idx]
        st.markdown(f'<div style="text-align:center;font-size:.78rem;color:var(--mist);">Photo {idx+1} of {len(media)}</div>', unsafe_allow_html=True)
        st.image(m["media_data"], use_container_width=True)
        if m.get("caption"):
            st.markdown(f'<div style="text-align:center;font-size:.9rem;color:var(--ink);margin:.4rem 0;">{_esc(m["caption"])}</div>', unsafe_allow_html=True)
        if m.get("location"):
            st.markdown(f'<div style="text-align:center;font-size:.76rem;color:var(--mist);">📍 {_esc(m["location"])}</div>', unsafe_allow_html=True)
        nav1, nav2, nav3 = st.columns([1, 2, 1])
        with nav1:
            if st.button("◀ Prev", use_container_width=True, key="slide_prev"):
                st.session_state.slideshow_idx = (idx - 1) % len(media); st.rerun()
        with nav2:
            if m.get("taken_on"):
                st.markdown(f'<div style="text-align:center;font-size:.76rem;color:var(--mist);">📅 {_esc(m["taken_on"])}</div>', unsafe_allow_html=True)
        with nav3:
            if st.button("Next ▶", use_container_width=True, key="slide_next"):
                st.session_state.slideshow_idx = (idx + 1) % len(media); st.rerun()

    elif st.session_state.album_view == "timeline":
        from collections import defaultdict
        by_date = defaultdict(list)
        for m in media:
            key = str(m.get("taken_on") or m["created_at"].date() if m.get("created_at") else "Unknown")
            by_date[key].append(m)
        for dt in sorted(by_date.keys(), reverse=True):
            st.markdown(f'<div class="tl-event"><div class="tl-dot"></div><div class="tl-card">', unsafe_allow_html=True)
            try: dt_fmt = date.fromisoformat(dt).strftime("%d %B %Y")
            except: dt_fmt = dt
            st.markdown(f'<div style="font-size:.78rem;color:var(--mist);margin-bottom:.5rem;">📅 {dt_fmt} — {len(by_date[dt])} photo(s)</div>', unsafe_allow_html=True)
            tl_cols = st.columns(min(len(by_date[dt]), 4))
            for j, m in enumerate(by_date[dt]):
                with tl_cols[j % 4]:
                    st.image(m["media_data"], use_container_width=True)
                    if m.get("caption"): st.caption(m["caption"])
            st.markdown('</div></div>', unsafe_allow_html=True)

    if alb["user_id"] == uid:
        st.markdown('<hr class="fancy-divider">', unsafe_allow_html=True)
        with st.expander("⚠️ Danger Zone"):
            if st.button("🗑️ Delete Album", key="del_album"):
                q_exec("DELETE FROM family_albums WHERE id=%s", (alb_id,))
                set_msg("Album deleted.", "info")
                st.session_state.current_album_id = None; st.rerun()

# ══════════════════════════════════════════════════════════════════════════════
# 3.2  FAMILY DIARY
# ══════════════════════════════════════════════════════════════════════════════
def _family_diary_tab(uid):
    mode = st.session_state.diary_mode

    if mode in ("new", "edit"):
        entry = None
        if mode == "edit" and st.session_state.diary_entry_id:
            entry = q_one("SELECT * FROM family_diary WHERE id=%s AND user_id=%s",
                          (st.session_state.diary_entry_id, uid))
        if mode == "edit" and not entry:
            set_msg("Entry not found.", "error"); st.session_state.diary_mode = "list"; st.rerun()

        st.markdown(f'<div style="font-family:\'Cormorant Garamond\',serif;font-size:1.45rem;font-weight:700;color:var(--bark);margin-bottom:.8rem;">{"✏️ Edit Entry" if mode=="edit" else "📝 New Diary Entry"}</div>', unsafe_allow_html=True)

        d_title   = st.text_input("Title *", value=entry["title"] if entry else "", placeholder="", key="d_title")
        d_date    = st.date_input("Date", value=ensure_dob(entry["entry_date"]) if entry else date.today(), key="d_date", format="DD/MM/YYYY")
        d_content = st.text_area("Write your entry…", value=entry["content"] if entry else "",
            height=280, key="d_content", placeholder="")

        col1, col2, col3 = st.columns(3)
        with col1:
            mood_opts = [""] + MOODS
            d_mood = st.selectbox("Mood", mood_opts,
                index=mood_opts.index(entry["mood"]) if entry and entry["mood"] in mood_opts else 0,
                key="d_mood")
        with col2:
            d_tags = st.text_input("Tags", value=entry["tags"] if entry else "",
                placeholder="", key="d_tags")
        with col3:
            priv_opts = ["private", "dynasty"]
            d_priv = st.selectbox("Privacy", priv_opts,
                index=priv_opts.index(entry["privacy"]) if entry and entry["privacy"] in priv_opts else 0,
                key="d_priv",
                format_func=lambda x: "🔒 Private" if x == "private" else "🏰 Dynasty")

        btn1, btn2, btn3, btn4 = st.columns(4)
        with btn1:
            if st.button("← Back", key="d_back"):
                st.session_state.diary_mode = "list"; st.rerun()
        with btn2:
            if st.button("💾 Save Draft", key="d_draft"):
                if not d_title.strip():
                    set_msg("Title required.", "error"); st.rerun()
                if mode == "new":
                    q_exec("INSERT INTO family_diary(user_id,title,content,tags,mood,privacy,is_draft,entry_date) VALUES(%s,%s,%s,%s,%s,%s,TRUE,%s)",
                           (uid, d_title.strip(), d_content.strip(), d_tags.strip(), d_mood, d_priv, d_date))
                else:
                    q_exec("UPDATE family_diary SET title=%s,content=%s,tags=%s,mood=%s,privacy=%s,is_draft=TRUE,entry_date=%s,updated_at=NOW() WHERE id=%s",
                           (d_title.strip(), d_content.strip(), d_tags.strip(), d_mood, d_priv, d_date, entry["id"]))
                set_msg("Draft saved! 📝", "success")
                st.session_state.diary_mode = "list"; st.rerun()
        with btn3:
            if st.button("✅ Publish", type="primary", key="d_publish"):
                if not d_title.strip() or not d_content.strip():
                    set_msg("Title and content required.", "error"); st.rerun()
                if mode == "new":
                    q_exec("INSERT INTO family_diary(user_id,title,content,tags,mood,privacy,is_draft,entry_date) VALUES(%s,%s,%s,%s,%s,%s,FALSE,%s)",
                           (uid, d_title.strip(), d_content.strip(), d_tags.strip(), d_mood, d_priv, d_date))
                else:
                    q_exec("UPDATE family_diary SET title=%s,content=%s,tags=%s,mood=%s,privacy=%s,is_draft=FALSE,entry_date=%s,updated_at=NOW() WHERE id=%s",
                           (d_title.strip(), d_content.strip(), d_tags.strip(), d_mood, d_priv, d_date, entry["id"]))
                set_msg("Entry published! ✨", "success")
                st.session_state.diary_mode = "list"; st.rerun()
        with btn4:
            if mode == "edit" and st.button("🗑️ Delete", key="d_del"):
                q_exec("DELETE FROM family_diary WHERE id=%s AND user_id=%s", (entry["id"], uid))
                set_msg("Entry deleted.", "info")
                st.session_state.diary_mode = "list"; st.rerun()
        show_msg()
        return

    if mode == "view" and st.session_state.diary_entry_id:
        entry = q_one("SELECT * FROM family_diary WHERE id=%s", (st.session_state.diary_entry_id,))
        if not entry:
            set_msg("Entry not found.", "error"); st.session_state.diary_mode = "list"; st.rerun()
        entry = dict(entry)
        c1, c2 = st.columns([1, 3])
        with c1:
            if st.button("← Diary", key="d_view_back"): st.session_state.diary_mode = "list"; st.rerun()
        with c2:
            if entry["user_id"] == uid:
                if st.button("✏️ Edit", key="d_edit_btn", type="primary"):
                    st.session_state.diary_entry_id = entry["id"]
                    st.session_state.diary_mode = "edit"; st.rerun()
        mood_str = f'<span class="diary-mood">{entry["mood"]}</span>' if entry.get("mood") else ""
        st.markdown(f"""
        <div class="diary-date">{ensure_dob(entry['entry_date']).strftime('%A, %d %B %Y')}</div>
        <div style="font-family:'Cormorant Garamond',serif;font-size:1.8rem;font-weight:700;color:var(--bark);">{mood_str}{_esc(entry['title'])}</div>
        """, unsafe_allow_html=True)
        if entry.get("tags"):
            for t in entry["tags"].split(","):
                if t.strip(): st.markdown(f'<span class="badge badge-blue"># {_esc(t.strip())}</span>', unsafe_allow_html=True)
        st.markdown('<hr class="fancy-divider">', unsafe_allow_html=True)
        st.markdown(f'<div class="diary-full-content">{_esc(entry["content"])}</div>', unsafe_allow_html=True)
        st.markdown(f'<div style="font-size:.72rem;color:var(--mist);margin-top:1rem;">{"🔒 Private" if entry["privacy"]=="private" else "🏰 Dynasty"} · {"Draft" if entry["is_draft"] else "Published"}</div>', unsafe_allow_html=True)
        return

    st.markdown('<div style="font-family:\'Cormorant Garamond\',serif;font-size:1.55rem;font-weight:700;color:var(--bark);margin-bottom:.8rem;">📖 Family Diary</div>', unsafe_allow_html=True)

    col_a, col_b, col_c = st.columns([2, 1, 1])
    with col_a:
        d_search = st.text_input("Search entries…", placeholder="Keywords, tags…", key="d_search", label_visibility="collapsed")
    with col_b:
        d_filter = st.selectbox("Filter", ["All", "Published", "Drafts", "Private", "Dynasty"],
            key="d_filter", label_visibility="collapsed")
    with col_c:
        if st.button("📝 New Entry", type="primary", use_container_width=True, key="new_diary_btn"):
            st.session_state.diary_mode = "new"; st.rerun()

    show_msg()

    sql = "SELECT * FROM family_diary WHERE user_id=%s"
    params = [uid]
    if d_search:
        sql += " AND (title ILIKE %s OR content ILIKE %s OR tags ILIKE %s)"
        params += [f"%{d_search}%"] * 3
    if d_filter == "Published": sql += " AND is_draft=FALSE"
    elif d_filter == "Drafts":  sql += " AND is_draft=TRUE"
    elif d_filter == "Private": sql += " AND privacy='private'"
    elif d_filter == "Dynasty": sql += " AND privacy='dynasty'"
    sql += " ORDER BY entry_date DESC LIMIT 50"
    entries = q_all(sql, tuple(params))

    if not entries:
        st.markdown('<div class="msg-info">No diary entries yet. Write your first one! ✍️</div>', unsafe_allow_html=True)
        return

    for e in entries:
        e = dict(e)
        ed = ensure_dob(e["entry_date"])
        preview = e["content"][:160].replace("\n", " ") + ("…" if len(e["content"]) > 160 else "")
        mood_str = f'<span class="diary-mood">{e["mood"]}</span>' if e.get("mood") else ""
        draft_badge = '<span class="badge badge-gold">Draft</span>' if e.get("is_draft") else ""
        priv_badge = "🔒" if e["privacy"] == "private" else "🏰"

        tags_html = (
            '<div style="margin-top:.35rem;">'
            + "".join(f'<span class="badge badge-blue"># {_esc(t.strip())}</span>' for t in e["tags"].split(",") if t.strip())
            + '</div>'
        ) if e.get("tags") else ""
        st.markdown(f"""
        <div class="diary-entry">
            <div class="diary-date">{priv_badge} {ed.strftime('%d %B %Y')} {draft_badge}</div>
            <div class="diary-title">{mood_str}{_esc(e['title'])}</div>
            <div class="diary-preview">{_esc(preview)}</div>
            {tags_html}
        </div>""", unsafe_allow_html=True)
        if st.button("→ Read", key=f"read_entry_{e['id']}", use_container_width=True):
            st.session_state.diary_entry_id = e["id"]
            st.session_state.diary_mode = "view"; st.rerun()

# ══════════════════════════════════════════════════════════════════════════════
# 3.3  FAMILY TIMELINE
# ══════════════════════════════════════════════════════════════════════════════
def _family_timeline_tab(uid, dynasty):
    st.markdown('<div style="font-family:\'Cormorant Garamond\',serif;font-size:1.55rem;font-weight:700;color:var(--bark);margin-bottom:.8rem;">📅 Family Timeline</div>', unsafe_allow_html=True)

    col_f1, col_f2, col_f3, col_f4 = st.columns([2, 1.5, 1.5, 1.2])
    with col_f1:
        et_types_opts = ["All"] + EVENT_TYPES
        tl_filter = st.selectbox("Event Type", et_types_opts,
            index=et_types_opts.index(st.session_state.tl_filter) if st.session_state.tl_filter in et_types_opts else 0,
            key="tl_type_sel", label_visibility="collapsed")
        st.session_state.tl_filter = tl_filter
    with col_f2:
        branch_opts = ["Full Dynasty", "Personal", "Branch"]
        tl_branch_disp = st.selectbox("Branch", branch_opts,
            index=branch_opts.index(st.session_state.tl_branch) if st.session_state.tl_branch in branch_opts else 0,
            key="tl_branch_sel", label_visibility="collapsed")
        st.session_state.tl_branch = tl_branch_disp
    with col_f3:
        tl_search = st.text_input("Search events…", placeholder="Name, place…", key="tl_search", label_visibility="collapsed")
    with col_f4:
        if st.button("➕ Add Event", type="primary", use_container_width=True, key="tl_add_btn"):
            st.session_state["_tl_adding"] = True

    if st.session_state.get("_tl_adding"):
        with st.expander("📌 Add Timeline Event", expanded=True):
            et_col1, et_col2 = st.columns(2)
            with et_col1:
                ev_type  = st.selectbox("Event Type *", EVENT_TYPES, key="ev_type")
                ev_title = st.text_input("Title *", placeholder="", key="ev_title")
                ev_date  = st.date_input("Event Date *", key="ev_date", format="DD/MM/YYYY")
                ev_loc   = st.text_input("Location", placeholder="", key="ev_loc")
            with et_col2:
                ev_desc  = st.text_area("Description", placeholder="", key="ev_desc", height=100)
                ev_tags  = st.text_input("Tags", placeholder="", key="ev_tags")
                ev_priv  = st.selectbox("Privacy", ["dynasty", "private"], key="ev_priv",
                    format_func=lambda x: "🏰 Dynasty" if x == "dynasty" else "🔒 Private")
                ev_media_file = st.file_uploader("Attach Photo (optional)", type=["jpg","jpeg","png","webp"], key="ev_media")

            ec1, ec2 = st.columns(2)
            with ec1:
                if st.button("Cancel", key="ev_cancel"):
                    st.session_state["_tl_adding"] = False; st.rerun()
            with ec2:
                if st.button("Add to Timeline", type="primary", key="ev_save"):
                    if not ev_title.strip():
                        set_msg("Event title required.", "error")
                    else:
                        media_data = ""
                        if ev_media_file:
                            md, err = process_photo_rect(ev_media_file, 600, 400)
                            if err: set_msg(err, "error")
                            else: media_data = md
                        q_exec("""INSERT INTO family_timeline
                                  (user_id,dynasty_name,event_type,title,description,event_date,location,tags,media_data,privacy)
                                  VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                               (uid, dynasty, ev_type, ev_title.strip(), ev_desc.strip(),
                                ev_date, ev_loc.strip(), ev_tags.strip(), media_data, ev_priv))
                        set_msg(f"Event '{ev_title}' added to timeline! 🎉", "success")
                        st.session_state["_tl_adding"] = False
                    st.rerun()

    show_msg()

    if st.session_state.tl_branch == "Personal":
        tl_sql = "SELECT t.*, u.full_name as creator_name FROM family_timeline t LEFT JOIN users u ON u.id=t.user_id WHERE t.user_id=%s"
        tl_params = [uid]
    else:
        tl_sql = "SELECT t.*, u.full_name as creator_name FROM family_timeline t LEFT JOIN users u ON u.id=t.user_id WHERE (t.dynasty_name=%s AND t.privacy='dynasty') OR t.user_id=%s"
        tl_params = [dynasty, uid]

    if st.session_state.tl_filter != "All":
        tl_sql += " AND t.event_type=%s"
        tl_params.append(st.session_state.tl_filter)
    if tl_search:
        tl_sql += " AND (t.title ILIKE %s OR t.description ILIKE %s OR t.location ILIKE %s)"
        tl_params += [f"%{tl_search}%"] * 3
    tl_sql += " ORDER BY t.event_date DESC LIMIT 80"
    events = q_all(tl_sql, tuple(tl_params))

    if not events:
        st.markdown('<div class="msg-info">No timeline events yet. Add your family\'s first milestone! 🌟</div>', unsafe_allow_html=True)
        return

    st.markdown(f'<div style="font-size:.82rem;color:var(--mist);margin-bottom:.6rem;">{len(events)} event(s) across {len(set(ev["event_type"] for ev in events))} type(s)</div>', unsafe_allow_html=True)

    from collections import defaultdict
    by_decade = defaultdict(list)
    for ev in events:
        yr = ev["event_date"].year if hasattr(ev["event_date"], "year") else int(str(ev["event_date"])[:4])
        decade = (yr // 10) * 10
        by_decade[decade].append(ev)

    for decade in sorted(by_decade.keys(), reverse=True):
        st.markdown(f"""
        <div style="font-family:'Cormorant Garamond',serif;font-size:1.25rem;font-weight:700;
                    color:var(--bark);margin:.5rem 0 .8rem;padding-left:.3rem;">
            {decade}s
        </div>""", unsafe_allow_html=True)

        for ev in sorted(by_decade[decade], key=lambda e: e["event_date"], reverse=True):
            ev = dict(ev)
            type_colors = {
                "🎂 Birth": "#059669", "💍 Marriage": "#C9A84C", "⚰️ Death": "#6B7280",
                "🏠 Migration": "#2563EB", "🎓 Education": "#7C3AED", "💼 Career": "#D97706",
            }
            dot_color = next((v for k, v in type_colors.items() if k in ev["event_type"]), "#C9A84C")

            st.markdown(f"""
            <div class="tl-event">
                <div class="tl-dot" style="background:{dot_color};box-shadow:0 0 0 2px {dot_color};"></div>
                <div class="tl-card">
                    <div style="display:flex;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;gap:.3rem;">
                        <div>
                            <div class="tl-event-type">{ev['event_type']}</div>
                            <div class="tl-title">{ev['title']}</div>
                        </div>
                        <div style="text-align:right;">
                            <div class="tl-date">{ev['event_date'].strftime('%d %b %Y') if hasattr(ev['event_date'],'strftime') else ev['event_date']}</div>
                            <div style="font-size:.7rem;color:var(--mist);">by {ev.get('creator_name','')}</div>
                        </div>
                    </div>
                    {f'<div class="tl-desc">{_esc(ev["description"])}</div>' if ev.get("description") else ""}
                    {f'<div class="tl-loc">📍 {_esc(ev["location"])}</div>' if ev.get("location") else ""}
                    {f'<div style="margin-top:.4rem;">' + "".join(f'<span class="badge badge-blue"># {_esc(t.strip())}</span>' for t in ev["tags"].split(",") if t.strip()) + '</div>' if ev.get("tags") else ""}
                </div>
            </div>""", unsafe_allow_html=True)

            col_img, col_del = st.columns([4, 1])
            with col_img:
                if ev.get("media_data"):
                    st.image(ev["media_data"], width=300)
            with col_del:
                if ev["user_id"] == uid:
                    if st.button("🗑️", key=f"del_ev_{ev['id']}", help="Delete event"):
                        q_exec("DELETE FROM family_timeline WHERE id=%s", (ev["id"],))
                        set_msg("Event removed.", "info"); st.rerun()

# ══════════════════════════════════════════════════════════════════════════════
# FAMILY LINKS TAB — with bidirectional link support (PATCHED)
# ══════════════════════════════════════════════════════════════════════════════
def _family_links_tab(uid):
    u = st.session_state.user
    links = get_links(uid)

    st.markdown('<div class="card-title">👨‍👩‍👧‍👦 Family Links</div>', unsafe_allow_html=True)

    if links:
        # Normalize relation names before grouping so variant spellings
        # (e.g. "Brother-in-law (Jija)") are bucketed under the canonical key.
        grouped = {}
        for lk in links:
            canonical_rel = normalize_relation(lk["relation"])
            grouped.setdefault(canonical_rel, []).append(lk)

        # Track any relations that don't belong to any known group
        ungrouped_rels = set(grouped.keys()) - set(
            r for rels in RELATION_GROUPS.values() for r in rels
        )

        for group_label, group_rels in RELATION_GROUPS.items():
            group_hits = [r for r in group_rels if r in grouped]
            if not group_hits:
                continue
            st.markdown(
                f'<div style="font-size:.7rem;text-transform:uppercase;'
                f'letter-spacing:1.2px;color:var(--mist);margin:.75rem 0 .25rem;">'
                f'{group_label}</div>',
                unsafe_allow_html=True
            )
            for rel in group_hits:
                for lk in grouped[rel]:
                    name    = lk.get("linked_name") or lk["member_name"]
                    dynasty = f"· {lk['linked_dynasty']}" if lk.get("linked_dynasty") else ""
                    # Show canonical relation; note original in tooltip if different
                    raw_rel = lk["relation"]
                    display_rel = rel if rel == raw_rel else f"{rel}"
                    badge   = (
                        '<span class="badge badge-green">✓ Verified</span>'
                        if lk.get("member_id")
                        else '<span class="badge badge-gold">Unregistered</span>'
                    )
                    lk_init = "".join(p[0].upper() for p in name.split()[:2])
                    mini_av = avatar_html(lk.get("linked_photo") or None, lk_init, 30)
                    c1, c2  = st.columns([5, 1])
                    with c1:
                        st.markdown(
                            f'<div class="rel-chip">{mini_av}'
                            f'<span class="rel-type">{_esc(display_rel)}</span>'
                            f'<span>{_esc(name)}</span>'
                            f'<span style="color:var(--mist);font-size:.78rem;">{_esc(dynasty)}</span>'
                            f'{badge}</div>',
                            unsafe_allow_html=True
                        )
                    with c2:
                        if st.button("✕", key=f"rm_lk_{lk['id']}", help="Remove link"):
                            _remove_link_handler(lk, uid, name)
                            st.rerun()

        # Show any truly unrecognized relations under "Others"
        if ungrouped_rels:
            st.markdown(
                '<div style="font-size:.7rem;text-transform:uppercase;'
                'letter-spacing:1.2px;color:var(--mist);margin:.75rem 0 .25rem;">'
                '🌐 Others</div>',
                unsafe_allow_html=True
            )
            for rel in sorted(ungrouped_rels):
                for lk in grouped[rel]:
                    name = lk.get("linked_name") or lk["member_name"]
                    badge = (
                        '<span class="badge badge-green">✓ Verified</span>'
                        if lk.get("member_id")
                        else '<span class="badge badge-gold">Unregistered</span>'
                    )
                    lk_init = "".join(p[0].upper() for p in name.split()[:2])
                    mini_av = avatar_html(lk.get("linked_photo") or None, lk_init, 30)
                    c1, c2  = st.columns([5, 1])
                    with c1:
                        st.markdown(
                            f'<div class="rel-chip">{mini_av}'
                            f'<span class="rel-type">{_esc(rel)}</span>'
                            f'<span>{_esc(name)}</span>{badge}</div>',
                            unsafe_allow_html=True
                        )
                    with c2:
                        if st.button("✕", key=f"rm_lk_{lk['id']}", help="Remove link"):
                            _remove_link_handler(lk, uid, name)
                            st.rerun()
    else:
        st.markdown(
            '<div class="msg-info">No family links yet. Add one below 👇</div>',
            unsafe_allow_html=True
        )

    st.markdown('<hr class="fancy-divider">', unsafe_allow_html=True)
    st.markdown("**🔗 Link a Registered Member**")

    with st.expander("Search & link a registered member", expanded=True):
        rel_type = relation_selectbox("Relation", key="add_rel", default="Son")
        sq = st.text_input("Search by name, email or dynasty", key="link_search")
        if sq:
            results = q_all(
                """SELECT * FROM users WHERE id != %s AND (
                    full_name ILIKE %s OR dynasty_name ILIKE %s OR email ILIKE %s
                ) LIMIT 10""",
                (uid, f"%{sq}%", f"%{sq}%", f"%{sq}%")
            )
            if results:
                for res in results:
                    dob_r    = ensure_dob(res["dob"])
                    res_init = "".join(p[0].upper() for p in res["full_name"].split()[:2])
                    rc1, rc2 = st.columns([3, 1])
                    with rc1:
                        _res_av = avatar_html(res.get("profile_photo") or None, res_init, 34)
                        st.markdown(
                            f'<div class="search-result" style="display:flex;align-items:center;gap:.6rem;">'
                            f'{_res_av}'
                            f'<div><strong>{_esc(res["full_name"])}</strong> · '
                            f'<span style="color:var(--mist);">{_esc(res["dynasty_name"])}</span> · '
                            f'Age {calc_age(dob_r)}'
                            f'{(" · " + _esc(res["current_city"])) if res.get("current_city") else " · —"}'
                            f'</div></div>',
                            unsafe_allow_html=True
                        )
                    with rc2:
                        if st.button("Link", key=f"lnk_{res['id']}"):
                            _link_button_handler(uid, res, rel_type)
                            st.rerun()
            else:
                st.markdown(
                    '<div class="msg-info">No members found.</div>',
                    unsafe_allow_html=True
                )

    st.markdown('<hr class="fancy-divider">', unsafe_allow_html=True)
    st.markdown("**➕ Add Unregistered Family Member**")
    with st.expander("Manually add a name"):
        mn = st.text_input("Member Name", key="manual_name")
        mr = relation_selectbox("Relation", key="manual_rel", default="Son")
        if st.button("Add Member", key="manual_add"):
            if not mn.strip():
                set_msg("Enter a name.", "error")
            else:
                # Unregistered members have no member_id so no reciprocal needed
                q_exec(
                    "INSERT INTO family_links(user_id, member_name, relation) VALUES(%s,%s,%s)",
                    (uid, mn.strip(), mr)
                )
                set_msg(f"Added {mn} as {mr}.", "success")
            st.rerun()


# ══════════════════════════════════════════════════════════════════════════════
# SETTINGS TAB
# ══════════════════════════════════════════════════════════════════════════════
def _settings_tab(uid):
    u = st.session_state.user
    initials = "".join(p[0].upper() for p in u["full_name"].split()[:2])
    st.markdown('<div class="card-title">⚙️ Edit Profile</div>', unsafe_allow_html=True)

    st.markdown("**📷 Profile Photo**")
    current_photo = u.get("profile_photo") or None
    new_photo_file = st.file_uploader("Upload new photo (JPG/PNG, max 800 KB)",
        type=["jpg","jpeg","png","webp"], key="settings_photo", label_visibility="collapsed")

    preview_photo = current_photo
    if new_photo_file:
        pd, err = process_photo(new_photo_file)
        if err: set_msg(err, "error")
        else: preview_photo = pd

    col_prev, col_btn = st.columns([1, 2])
    with col_prev:
        _prev_av    = avatar_html(preview_photo, initials, 76)
        _prev_label = "New preview" if new_photo_file else "Current photo"
        st.markdown(f'<div class="photo-preview-wrap">{_prev_av}'
            f'<span style="font-size:.75rem;color:var(--mist);">{_prev_label}</span>'
            f'</div>', unsafe_allow_html=True)
    with col_btn:
        st.write(""); st.write("")
        sc1, sc2 = st.columns(2)
        with sc1:
            if st.button("💾 Save Photo", type="primary", use_container_width=True, disabled=not new_photo_file):
                if new_photo_file:
                    pd, err = process_photo(new_photo_file)
                    if err: set_msg(err, "error")
                    else:
                        q_exec("UPDATE users SET profile_photo=%s WHERE id=%s", (pd, uid))
                        get_user.clear()
                        st.session_state.user = dict(get_user(uid))
                        set_msg("Profile photo updated! 📸", "success")
                st.rerun()
        with sc2:
            if st.button("🗑️ Remove", use_container_width=True, disabled=not current_photo):
                q_exec("UPDATE users SET profile_photo='' WHERE id=%s", (uid,))
                get_user.clear()
                st.session_state.user = dict(get_user(uid))
                set_msg("Photo removed.", "info"); st.rerun()

    st.markdown('<hr class="fancy-divider">', unsafe_allow_html=True)
    with st.form("edit_form"):
        fn  = st.text_input("Full Name",    value=u["full_name"])
        occ = st.text_input("Occupation",   value=u.get("occupation", ""))
        rel = st.text_input("Religion",     value=u.get("religion", ""))
        cst = st.text_input("Caste",        value=u.get("caste", ""))
        got = st.text_input("Gotram",       value=u.get("gotram", ""))
        bc  = st.text_input("Birth City",   value=u.get("birth_city", ""))
        cc  = st.text_input("Current City", value=u.get("current_city", ""))
        opts = ["Prefer not to say", "Male", "Female", "Other"]
        gen = st.selectbox("Gender", opts, index=opts.index(u.get("gender", "Prefer not to say")))
        dyn = st.text_input("Dynasty Name", value=u["dynasty_name"])
        if st.form_submit_button("💾 Save Changes", type="primary"):
            if not fn.strip() or not dyn.strip():
                set_msg("Full Name and Dynasty Name required.", "error")
            else:
                q_exec("""UPDATE users SET full_name=%s,occupation=%s,birth_city=%s,
                           current_city=%s,gender=%s,dynasty_name=%s,
                           religion=%s,caste=%s,gotram=%s WHERE id=%s""",
                       (fn.strip(), occ.strip(), bc.strip(), cc.strip(), gen, dyn.strip(),
                        rel.strip(), cst.strip(), got.strip(), uid))
                get_user.clear()
                st.session_state.user = dict(get_user(uid))
                set_msg("Profile updated! ✨", "success")
            st.rerun()

    st.markdown('<hr class="fancy-divider">', unsafe_allow_html=True)
    st.markdown("**Change Password**")
    with st.form("pass_form"):
        op  = st.text_input("Current Password", type="password")
        np1 = st.text_input("New Password",     type="password")
        np2 = st.text_input("Confirm New Password",  type="password")
        if st.form_submit_button("🔐 Update Password"):
            if not check_pw(op, u["password"]): set_msg("Current password wrong.", "error")
            elif len(np1) < 8: set_msg("New password ≥ 8 chars.", "error")
            elif np1 != np2:   set_msg("Passwords don't match.", "error")
            else:
                q_exec("UPDATE users SET password=%s WHERE id=%s", (hash_pw(np1), uid))
                get_user.clear()
                st.session_state.user = dict(get_user(uid))
                set_msg("Password changed! 🔒", "success")
            st.rerun()

    st.markdown('<hr class="fancy-divider">', unsafe_allow_html=True)
    if st.button("🚪 Logout", use_container_width=True):
        st.session_state.user = None; goto("landing"); st.rerun()

# ══════════════════════════════════════════════════════════════════════════════
# DASHBOARD
# ══════════════════════════════════════════════════════════════════════════════
def page_dashboard():
    u = st.session_state.user
    if not u: goto("login"); st.rerun()

    fresh = get_user(u["id"])
    if fresh: st.session_state.user = dict(fresh); u = st.session_state.user
    else: goto("login"); st.rerun()

    render_hero(); show_msg()

    initials = "".join(p[0].upper() for p in u["full_name"].split()[:2])
    dob      = ensure_dob(u["dob"])
    age      = calc_age(dob)
    dynasty  = u["dynasty_name"]
    links    = get_links(u["id"])
    family_cnt, dynasty_cnt, album_cnt, diary_cnt = get_dashboard_stats(u["id"], dynasty)

    _render_namaste_banner(u, initials, age)
    _render_stat_cards(family_cnt, dynasty_cnt, album_cnt, diary_cnt)

    tab_labels = [
        "👤 Profile", "👨‍👩‍👧‍👦 Links", "📖 Diary",
        "🔍 Search", "🌳 Tree", "📸 Album",
        "📅 Timeline", "📜 Activity", "⚙️ Settings",
    ]
    if st.session_state.active_tab >= len(tab_labels):
        st.session_state.active_tab = 0

    tabs = st.tabs(tab_labels)

    with tabs[0]:
        _detailed_profile_tab(u["id"])
    with tabs[1]:
        _family_links_tab(u["id"])
    with tabs[2]:
        _family_diary_tab(u["id"])
    with tabs[3]:
        _dynasty_search_tab(u["id"])
    with tabs[4]:
        st.markdown('<div style="font-family:\'Cormorant Garamond\',serif;font-size:1.4rem;font-weight:700;color:var(--bark);margin-bottom:.7rem;">🌳 Interactive Family Tree</div>', unsafe_allow_html=True)
        _tree_links = get_links(u["id"])
        if not _tree_links:
            st.markdown('<div class="msg-info">Go to <strong>Links</strong> tab to add family members first!</div>', unsafe_allow_html=True)
        else:
            _family_tree_tab(u["id"])
    with tabs[5]:
        _family_album_tab(u["id"], dynasty)
    with tabs[6]:
        _family_timeline_tab(u["id"], dynasty)
    with tabs[7]:
        feed = get_activity_feed(u["id"], dynasty)
        st.markdown('<div class="feed-title">📜 Recent Activity</div>', unsafe_allow_html=True)
        if feed:
            for item in feed:
                st.markdown(f"""
                <div class="feed-item">
                    <div class="feed-dot {item['dot']}"></div>
                    <div>
                        <div class="feed-text">{item['text']}</div>
                        <div class="feed-time">{fmt_feed_time(item['time'])}</div>
                    </div>
                </div>""", unsafe_allow_html=True)
        else:
            st.markdown('<div class="feed-empty">No recent activity yet. Start by adding family members! 🌱</div>', unsafe_allow_html=True)
    with tabs[8]:
        _settings_tab(u["id"])

# ── Router ────────────────────────────────────────────────────────────────────
p = st.session_state.page
if   p == "landing":   page_landing()
elif p == "login":     page_login()
elif p == "register":  page_register()
elif p == "dashboard":
    if st.session_state.user: page_dashboard()
    else: goto("login"); st.rerun()
else:
    goto("landing"); st.rerun()
