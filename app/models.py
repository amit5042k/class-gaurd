from sqlalchemy import (
    Column, Integer, String, Float, Boolean,
    DateTime, ForeignKey, Text, LargeBinary
)
from sqlalchemy.orm import declarative_base, relationship
from datetime import datetime

Base = declarative_base()


class Camera(Base):
    __tablename__ = "cameras"
    id              = Column(Integer, primary_key=True, autoincrement=True)
    name            = Column(String(100), nullable=False)
    brand           = Column(String(50), nullable=False, default="Generic RTSP")
    camera_type     = Column(String(50), default="IP Camera")
    connection_type = Column(String(50), default="Wired (Ethernet)")
    host            = Column(String(150), nullable=False)
    port            = Column(Integer, default=554)
    http_port       = Column(Integer, default=80)
    username        = Column(String(100), default="admin")
    password        = Column(String(200), default="")
    channel         = Column(Integer, default=1)
    rtsp_url        = Column(String(600))
    use_substream   = Column(Boolean, default=False)
    rtsp_transport  = Column(String(10), default="auto")  # auto | tcp | udp
    onvif_enabled   = Column(Boolean, default=False)
    is_active       = Column(Boolean, default=True)
    location        = Column(String(200))
    group_name      = Column(String(100), default="Default")
    nvr_id          = Column(Integer, ForeignKey("nvrs.id"), nullable=True)
    face_detection      = Column(Boolean, default=False)
    attendance_tracking = Column(Boolean, default=False)
    expression_monitor  = Column(Boolean, default=False)
    safety_watch        = Column(Boolean, default=False)
    plate_reading       = Column(Boolean, default=False)
    fall_watch          = Column(Boolean, default=False)
    crowd_limit         = Column(Integer, default=0)      # alert above so many people, 0 = off
    alarms_enabled      = Column(Boolean, default=False)  # a camera without a recorder
    recording_enabled   = Column(Boolean, default=False)
    recording_mode      = Column(String(20), default="off")  # off | continuous | motion
    created_at      = Column(DateTime, default=datetime.now)
    updated_at      = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class NVR(Base):
    __tablename__ = "nvrs"
    id             = Column(Integer, primary_key=True, autoincrement=True)
    name           = Column(String(100), nullable=False)
    brand          = Column(String(50), nullable=False, default="Hikvision")
    host           = Column(String(150), nullable=False)
    port           = Column(Integer, default=8000)
    http_port      = Column(Integer, default=80)
    username       = Column(String(100), default="admin")
    password       = Column(String(200), default="")
    total_channels = Column(Integer, default=4)
    is_active      = Column(Boolean, default=True)
    location       = Column(String(200))
    alarms_enabled = Column(Boolean, default=True)
    created_at     = Column(DateTime, default=datetime.now)
    cameras        = relationship("Camera", backref="nvr", foreign_keys=[Camera.nvr_id])


class Person(Base):
    __tablename__ = "persons"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    name          = Column(String(100), nullable=False)
    employee_id   = Column(String(50), unique=True, nullable=True)
    department    = Column(String(100))
    role          = Column(String(100))
    email         = Column(String(200))
    phone         = Column(String(20))
    parent_name   = Column(String(100))
    parent_phone  = Column(String(20))
    parent_email  = Column(String(200))
    notify_parent = Column(Boolean, default=False)  # did the parent agree to messages?
    telegram_code = Column(String(32), index=True)  # on the letter for the parents
    telegram_chats = Column(Text)                   # who is connected, see telegram_bot.py
    photo_path    = Column(String(500))
    face_encoding = Column(LargeBinary)
    is_active     = Column(Boolean, default=True)
    created_at    = Column(DateTime, default=datetime.now)
    attendances   = relationship("AttendanceRecord", back_populates="person")


class AttendanceRecord(Base):
    __tablename__ = "attendance_records"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    person_id     = Column(Integer, ForeignKey("persons.id"))
    camera_id     = Column(Integer, ForeignKey("cameras.id"), nullable=True)
    check_in      = Column(DateTime)
    check_out     = Column(DateTime)
    date          = Column(String(20))
    confidence    = Column(Float)
    snapshot_path = Column(String(500))
    marked_by     = Column(String(80))     # who entered it by hand (empty: the camera)
    person        = relationship("Person", back_populates="attendances")


class Holiday(Base):
    __tablename__ = "holidays"
    id         = Column(Integer, primary_key=True, autoincrement=True)
    name       = Column(String(120), nullable=False)
    first_day  = Column(String(10), nullable=False, index=True)    # 2026-12-25
    last_day   = Column(String(10), nullable=False)
    applies_to = Column(String(20), default="all")                 # all | students


class Leave(Base):
    __tablename__ = "leave"
    id         = Column(Integer, primary_key=True, autoincrement=True)
    person_id  = Column(Integer, ForeignKey("persons.id"), nullable=False, index=True)
    first_day  = Column(String(10), nullable=False, index=True)
    last_day   = Column(String(10), nullable=False)
    kind       = Column(String(40), default="Leave")
    reason     = Column(String(300))
    entered_by = Column(String(80))
    created_at = Column(DateTime, default=datetime.now)


class Message(Base):
    """A message to staff or parents, waiting or sent (app/core/messenger.py)."""
    __tablename__ = "messages"
    id          = Column(Integer, primary_key=True, autoincrement=True)
    created_at  = Column(DateTime, default=datetime.now, index=True)
    kind        = Column(String(20), nullable=False)       # alert | arrival | absent | test
    channel     = Column(String(20), nullable=False)
    recipient   = Column(String(200), nullable=False)
    name        = Column(String(120))
    subject     = Column(String(200))
    text        = Column(Text)
    values_json = Column(Text)
    template    = Column(String(120))
    picture     = Column(String(500))
    key         = Column(String(80), unique=True)          # stops sending twice
    status      = Column(String(12), default="waiting", index=True)
    error       = Column(String(300))
    tries       = Column(Integer, default=0)
    next_try    = Column(DateTime)
    sent_at     = Column(DateTime)


class Alert(Base):
    __tablename__ = "alerts"
    id               = Column(Integer, primary_key=True, autoincrement=True)
    camera_id        = Column(Integer, ForeignKey("cameras.id"), nullable=True)
    alert_type       = Column(String(50))
    description      = Column(Text)
    severity         = Column(String(20), default="medium")
    snapshot_path    = Column(String(500))
    is_acknowledged  = Column(Boolean, default=False)
    created_at       = Column(DateTime, default=datetime.now)


class ExpressionLog(Base):
    __tablename__ = "expression_logs"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    camera_id     = Column(Integer, ForeignKey("cameras.id"), nullable=True)
    person_id     = Column(Integer, ForeignKey("persons.id"), nullable=True)
    expression    = Column(String(50))
    confidence    = Column(Float)
    snapshot_path = Column(String(500))
    created_at    = Column(DateTime, default=datetime.now)


class Recording(Base):
    __tablename__ = "recordings"
    id         = Column(Integer, primary_key=True, autoincrement=True)
    camera_id  = Column(Integer, ForeignKey("cameras.id"), nullable=False, index=True)
    path       = Column(String(600), nullable=False)
    kind       = Column(String(20), default="continuous")  # continuous | motion | manual
    start_time = Column(DateTime, nullable=False, index=True)
    end_time   = Column(DateTime)
    size_bytes = Column(Integer, default=0)


class Zone(Base):
    __tablename__ = "zones"
    id         = Column(Integer, primary_key=True, autoincrement=True)
    camera_id  = Column(Integer, ForeignKey("cameras.id"), nullable=False)
    name       = Column(String(100), default="Restricted zone")
    points     = Column(Text, nullable=False)  # JSON [[x, y], ...] in frame pixels
    created_at = Column(DateTime, default=datetime.now)


class SchoolPlan(Base):
    """A drawing of the school or one floor; the picture is kept in the database so
    that backups contain it."""
    __tablename__ = "school_plans"
    id      = Column(Integer, primary_key=True, autoincrement=True)
    name    = Column(String(100), nullable=False)
    picture = Column(LargeBinary, nullable=False)


class PlanCamera(Base):
    """Where a camera hangs on a plan."""
    __tablename__ = "plan_cameras"
    id        = Column(Integer, primary_key=True, autoincrement=True)
    plan_id   = Column(Integer, ForeignKey("school_plans.id"), nullable=False, index=True)
    camera_id = Column(Integer, nullable=False)
    x         = Column(Float, nullable=False)          # 0..1 of the picture's width
    y         = Column(Float, nullable=False)
    angle     = Column(Float, default=0.0)             # direction it looks, 0 = right


class Vehicle(Base):
    """A vehicle the school knows."""
    __tablename__ = "vehicles"
    id         = Column(Integer, primary_key=True, autoincrement=True)
    plate      = Column(String(12), unique=True, nullable=False)     # HR26DK8337
    owner      = Column(String(120))
    kind       = Column(String(40), default="Other")
    phone      = Column(String(20))
    note       = Column(String(300))
    blocked    = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.now)


class VehiclePass(Base):
    """A vehicle seen by a camera."""
    __tablename__ = "vehicle_passes"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    plate         = Column(String(12), nullable=False, index=True)
    camera_id     = Column(Integer, nullable=True)
    first_seen    = Column(DateTime, default=datetime.now, index=True)
    last_seen     = Column(DateTime)
    confidence    = Column(Float)
    snapshot_path = Column(String(500))


class SafetyViolation(Base):
    __tablename__ = "safety_violations"
    id             = Column(Integer, primary_key=True, autoincrement=True)
    camera_id      = Column(Integer, ForeignKey("cameras.id"), nullable=True)
    violation_type = Column(String(100))
    description    = Column(Text)
    snapshot_path  = Column(String(500))
    is_resolved    = Column(Boolean, default=False)
    created_at     = Column(DateTime, default=datetime.now)


class User(Base):
    __tablename__ = "users"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    username      = Column(String(80), unique=True, nullable=False)
    full_name     = Column(String(120))
    password_hash = Column(String(300), nullable=False)
    role          = Column(String(20), nullable=False, default="viewer")
    is_active     = Column(Boolean, default=True)
    last_login    = Column(DateTime)
    created_at    = Column(DateTime, default=datetime.now)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id         = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(DateTime, default=datetime.now, index=True)
    username   = Column(String(80))
    action     = Column(String(60))
    details    = Column(Text)


class Sighting(Base):
    """A recognised person seen on a camera (person tracking)."""
    __tablename__ = "sightings"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    person_id     = Column(Integer, ForeignKey("persons.id"), nullable=False, index=True)
    camera_id     = Column(Integer, ForeignKey("cameras.id"), nullable=True)
    seen_at       = Column(DateTime, default=datetime.now, index=True)
    confidence    = Column(Float)
    snapshot_path = Column(String(500))
