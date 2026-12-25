"""Persistent website account and preference models."""

from datetime import datetime, timezone

from flask_login import UserMixin

from extensions import db


SENSITIVITY_CATEGORIES = {
    "asthma_respiratory": "Asthma / respiratory sensitivity",
    "older_adult": "Older adult",
    "child": "Child",
    "heart_condition": "Heart condition",
    "general_user": "General user",
}

ALERT_FREQUENCIES = {
    "immediate": "Immediate (when air quality crosses threshold)",
    "hourly": "Hourly digest",
    "daily_summary": "Daily summary",
}


def utc_now():
    return datetime.now(timezone.utc)


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), nullable=False, unique=True, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)

    profile = db.relationship(
        "UserProfile",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )
    push_subscriptions = db.relationship(
        "PushSubscription",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    alert_history = db.relationship(
        "AlertHistory",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    alert_state = db.relationship(
        "AlertState",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    alert_audits = db.relationship(
        "AlertAudit",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    monitoring_state = db.relationship(
        "MonitoringState",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )


class UserProfile(db.Model):
    __tablename__ = "user_profiles"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    city = db.Column(db.String(120), nullable=True)
    sensitivity_category = db.Column(db.String(40), nullable=True)
    notifications_enabled = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    alert_frequency = db.Column(
        db.String(32), nullable=False, default="immediate", server_default="immediate"
    )
    notify_on_improvement = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )

    user = db.relationship("User", back_populates="profile")


class PushSubscription(db.Model):
    __tablename__ = "push_subscriptions"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    endpoint_ciphertext = db.Column(db.Text, nullable=False)
    endpoint_fingerprint = db.Column(db.String(64), nullable=False, unique=True)
    p256dh_key_ciphertext = db.Column(db.Text, nullable=False)
    auth_key_ciphertext = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)

    user = db.relationship("User", back_populates="push_subscriptions")


class AlertHistory(db.Model):
    __tablename__ = "alert_history"
    __table_args__ = (
        db.UniqueConstraint(
            "user_id",
            "location_key",
            "event_type",
            "reading_fingerprint",
            name="uq_alert_event_reading",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    city = db.Column(db.String(120), nullable=False)
    category = db.Column(db.String(80), nullable=False)
    aqi = db.Column(db.Integer, nullable=True)
    message = db.Column(db.String(500), nullable=False)
    event_type = db.Column(db.String(40), nullable=True)
    previous_category = db.Column(db.String(40), nullable=True)
    priority = db.Column(db.String(20), nullable=True)
    location_key = db.Column(db.String(160), nullable=True)
    reading_fingerprint = db.Column(db.String(64), nullable=True)
    pm25 = db.Column(db.Float, nullable=True)
    pm10 = db.Column(db.Float, nullable=True)
    scale = db.Column(db.String(80), nullable=True)
    source = db.Column(db.String(100), nullable=True)
    reading_timestamp = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)

    user = db.relationship("User", back_populates="alert_history")


class AlertState(db.Model):
    __tablename__ = "alert_states"
    __table_args__ = (
        db.UniqueConstraint("user_id", "location_key", name="uq_alert_state_user_location"),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    location_key = db.Column(db.String(160), nullable=False)
    city = db.Column(db.String(160), nullable=False)
    status = db.Column(db.String(30), nullable=False)
    current_category = db.Column(db.String(40), nullable=True)
    current_aqi = db.Column(db.Integer, nullable=True)
    last_reading_fingerprint = db.Column(db.String(64), nullable=True)
    last_reading_timestamp = db.Column(db.DateTime(timezone=True), nullable=True)
    last_event_at = db.Column(db.DateTime(timezone=True), nullable=True)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)

    user = db.relationship("User", back_populates="alert_state")


class AlertAudit(db.Model):
    __tablename__ = "alert_audit"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    location_key = db.Column(db.String(160), nullable=False)
    city = db.Column(db.String(160), nullable=False)
    outcome = db.Column(db.String(40), nullable=False)
    reason = db.Column(db.String(80), nullable=True)
    event_type = db.Column(db.String(40), nullable=True)
    category = db.Column(db.String(40), nullable=True)
    aqi = db.Column(db.Integer, nullable=True)
    pm25 = db.Column(db.Float, nullable=True)
    pm10 = db.Column(db.Float, nullable=True)
    scale = db.Column(db.String(80), nullable=True)
    source = db.Column(db.String(100), nullable=True)
    reading_fingerprint = db.Column(db.String(64), nullable=True)
    reading_timestamp = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)

    user = db.relationship("User", back_populates="alert_audits")


class MonitoringState(db.Model):
    __tablename__ = "monitoring_state"

    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    last_checked_at = db.Column(db.DateTime(timezone=True), nullable=True)
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )

    user = db.relationship("User", back_populates="monitoring_state")
