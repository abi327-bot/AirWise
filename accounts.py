"""Website authentication and owner-scoped account APIs."""

import os
from urllib.parse import urlsplit

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required, login_user, logout_user
from flask_wtf.csrf import generate_csrf
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

from extensions import db, login_manager
from forms import LoginForm, NotificationSettingsForm, ProfileForm, RegistrationForm
from models import (
    ALERT_FREQUENCIES,
    AlertHistory,
    MonitoringState,
    PushSubscription,
    SENSITIVITY_CATEGORIES,
    User,
    UserProfile,
)
from sensitive_data import encrypt_subscription_value, subscription_endpoint_fingerprint

accounts = Blueprint("accounts", __name__)


@login_manager.user_loader
def load_user(user_id):
    try:
        return db.session.get(User, int(user_id))
    except (TypeError, ValueError):
        return None


@login_manager.unauthorized_handler
def handle_unauthorized():
    if request.path.startswith("/api/"):
        return jsonify({"error": "authentication_required"}), 401
    return redirect(url_for("accounts.login"))


def _profile_payload(profile):
    if profile is None:
        return {"city": "", "sensitivity_category": ""}
    return {
        "city": profile.city or "",
        "sensitivity_category": profile.sensitivity_category or "",
    }


def _profile_for_current_user():
    profile = UserProfile.query.filter_by(user_id=current_user.id).first()
    if profile is None:
        profile = UserProfile(user_id=current_user.id)
        db.session.add(profile)
    return profile


def _notifications_payload(profile):
    if profile is None:
        return {
            "notifications_enabled": False,
            "alert_frequency": "immediate",
            "notify_on_improvement": False,
        }
    return {
        "notifications_enabled": bool(profile.notifications_enabled),
        "alert_frequency": profile.alert_frequency or "immediate",
        "notify_on_improvement": bool(profile.notify_on_improvement),
    }


def _sync_monitoring_state(enabled):
    state = MonitoringState.query.filter_by(user_id=current_user.id).first()
    if state is None:
        state = MonitoringState(user_id=current_user.id, enabled=bool(enabled))
        db.session.add(state)
    else:
        state.enabled = bool(enabled)


@accounts.route("/register", methods=["GET", "POST"])
def register():
    if current_user.is_authenticated:
        return redirect(url_for("accounts.profile"))

    form = RegistrationForm()
    if form.validate_on_submit():
        email = form.email.data.strip().casefold()
        if User.query.filter_by(email=email).first() is not None:
            form.email.errors.append("An account with that email already exists.")
            return render_template("register.html", form=form), 409

        user = User(
            email=email,
            password_hash=generate_password_hash(form.password.data, method="scrypt"),
        )
        db.session.add(user)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            form.email.errors.append("An account with that email already exists.")
            return render_template("register.html", form=form), 409

        login_user(user)
        flash("Your account has been created.", "success")
        return redirect(url_for("accounts.profile"))

    return render_template("register.html", form=form)


@accounts.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("web.home"))

    form = LoginForm()
    if form.validate_on_submit():
        email = form.email.data.strip().casefold()
        user = User.query.filter_by(email=email).first()
        if user is None or not check_password_hash(user.password_hash, form.password.data):
            form.password.errors.append("Email or password is incorrect.")
        else:
            login_user(user)
            flash("You are signed in.", "success")
            return redirect(url_for("web.home"))

    return render_template("login.html", form=form)


@accounts.post("/logout")
@login_required
def logout():
    logout_user()
    flash("You are signed out.", "success")
    return redirect(url_for("accounts.login"))


@accounts.route("/account/profile", methods=["GET", "POST"])
@login_required
def profile():
    profile = UserProfile.query.filter_by(user_id=current_user.id).first()
    form = ProfileForm(obj=profile)
    if request.method == "GET" and profile is None:
        form.sensitivity_category.data = ""
        form.alert_frequency.data = "immediate"

    if form.validate_on_submit():
        profile = _profile_for_current_user()
        profile.city = (form.city.data or "").strip() or None
        profile.sensitivity_category = form.sensitivity_category.data or None
        profile.notifications_enabled = bool(form.notifications_enabled.data)
        profile.alert_frequency = form.alert_frequency.data or "immediate"
        profile.notify_on_improvement = bool(form.notify_on_improvement.data)
        _sync_monitoring_state(profile.notifications_enabled)
        db.session.commit()
        flash("Your profile and notification preferences have been saved.", "success")
        return redirect(url_for("web.home"))
    if request.method == "POST":
        flash("Please correct the highlighted errors before saving.", "error")

    return render_template("profile.html", form=form)


@accounts.route("/account/notifications", methods=["GET", "POST"])
@login_required
def notifications():
    profile = UserProfile.query.filter_by(user_id=current_user.id).first()
    form = NotificationSettingsForm(obj=profile)
    if request.method == "GET" and profile is None:
        form.alert_frequency.data = "immediate"

    if form.validate_on_submit():
        profile = _profile_for_current_user()
        profile.notifications_enabled = bool(form.notifications_enabled.data)
        profile.alert_frequency = form.alert_frequency.data or "immediate"
        profile.notify_on_improvement = bool(form.notify_on_improvement.data)
        _sync_monitoring_state(profile.notifications_enabled)
        db.session.commit()
        flash("Your notification settings have been saved.", "success")
        return redirect(url_for("accounts.notifications"))
    if request.method == "POST":
        flash("Please correct the highlighted errors before saving.", "error")

    return render_template("notifications.html", form=form)


@accounts.get("/api/auth/status")
def auth_status():
    return jsonify({"authenticated": bool(current_user.is_authenticated)})


@accounts.get("/api/csrf-token")
def csrf_token():
    response = jsonify({"csrf_token": generate_csrf()})
    response.headers["Cache-Control"] = "no-store"
    return response


@accounts.route("/api/profile", methods=["GET", "PUT"])
@login_required
def api_profile():
    if request.method == "GET":
        profile = UserProfile.query.filter_by(user_id=current_user.id).first()
        return jsonify(_profile_payload(profile))

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "invalid_json"}), 400

    city = payload.get("city", "")
    category = payload.get("sensitivity_category", "")
    if not isinstance(city, str) or len(city.strip()) > 120:
        return jsonify({"error": "invalid_city"}), 400
    if category is not None and (
        not isinstance(category, str)
        or (category != "" and category not in SENSITIVITY_CATEGORIES)
    ):
        return jsonify({"error": "invalid_sensitivity_category"}), 400

    profile = _profile_for_current_user()
    profile.city = city.strip() or None
    profile.sensitivity_category = category or None
    db.session.commit()
    return jsonify(_profile_payload(profile))


@accounts.route("/api/notifications", methods=["GET", "PUT"])
@login_required
def api_notifications():
    if request.method == "GET":
        profile = UserProfile.query.filter_by(user_id=current_user.id).first()
        return jsonify(_notifications_payload(profile))

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "invalid_json"}), 400

    enabled = payload.get("notifications_enabled")
    frequency = payload.get("alert_frequency")
    improvement = payload.get("notify_on_improvement")

    if not isinstance(enabled, bool):
        return jsonify({"error": "invalid_notifications_enabled"}), 400
    if not isinstance(frequency, str) or frequency not in ALERT_FREQUENCIES:
        return jsonify({"error": "invalid_alert_frequency"}), 400
    if not isinstance(improvement, bool):
        return jsonify({"error": "invalid_notify_on_improvement"}), 400

    profile = _profile_for_current_user()
    profile.notifications_enabled = enabled
    profile.alert_frequency = frequency
    profile.notify_on_improvement = improvement
    _sync_monitoring_state(enabled)
    db.session.commit()
    return jsonify(_notifications_payload(profile))


@accounts.route("/api/subscriptions", methods=["GET", "POST"])
@login_required
def api_subscriptions():
    if request.method == "GET":
        subscriptions = PushSubscription.query.filter_by(
            user_id=current_user.id
        ).order_by(PushSubscription.created_at.desc()).all()
        return jsonify(
            {
                "subscriptions": [
                    {"id": item.id, "created_at": item.created_at.isoformat()}
                    for item in subscriptions
                ]
            }
        )

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "invalid_json"}), 400

    endpoint = payload.get("endpoint")
    keys = payload.get("keys")
    if not isinstance(endpoint, str) or len(endpoint) > 2048:
        return jsonify({"error": "invalid_subscription"}), 400
    try:
        parsed_endpoint = urlsplit(endpoint)
    except ValueError:
        return jsonify({"error": "invalid_subscription"}), 400
    if parsed_endpoint.scheme != "https" or not parsed_endpoint.hostname:
        return jsonify({"error": "invalid_subscription"}), 400
    if not isinstance(keys, dict):
        return jsonify({"error": "invalid_subscription"}), 400

    p256dh_key = keys.get("p256dh")
    auth_key = keys.get("auth")
    if (
        not isinstance(p256dh_key, str)
        or not isinstance(auth_key, str)
        or not p256dh_key
        or not auth_key
        or len(p256dh_key) > 512
        or len(auth_key) > 512
    ):
        return jsonify({"error": "invalid_subscription"}), 400

    endpoint_fingerprint = subscription_endpoint_fingerprint(endpoint)
    existing = PushSubscription.query.filter_by(
        endpoint_fingerprint=endpoint_fingerprint
    ).first()
    if existing is not None and existing.user_id != current_user.id:
        return jsonify({"error": "subscription_conflict"}), 409
    if existing is None:
        existing = PushSubscription(
            user_id=current_user.id,
            endpoint_ciphertext=encrypt_subscription_value(endpoint),
            endpoint_fingerprint=endpoint_fingerprint,
            p256dh_key_ciphertext=encrypt_subscription_value(p256dh_key),
            auth_key_ciphertext=encrypt_subscription_value(auth_key),
        )
        db.session.add(existing)
    else:
        existing.endpoint_ciphertext = encrypt_subscription_value(endpoint)
        existing.p256dh_key_ciphertext = encrypt_subscription_value(p256dh_key)
        existing.auth_key_ciphertext = encrypt_subscription_value(auth_key)

    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "subscription_conflict"}), 409

    return jsonify({"id": existing.id}), 201


@accounts.delete("/api/subscriptions/<int:subscription_id>")
@login_required
def delete_subscription(subscription_id):
    subscription = PushSubscription.query.filter_by(
        id=subscription_id,
        user_id=current_user.id,
    ).first()
    if subscription is None:
        return jsonify({"error": "not_found"}), 404

    db.session.delete(subscription)
    db.session.commit()
    return jsonify({"status": "deleted"})


@accounts.get("/api/push/vapid-public-key")
@login_required
def vapid_public_key():
    key = (
        current_app.config.get("VAPID_PUBLIC_KEY")
        or os.getenv("AIRWISE_VAPID_PUBLIC_KEY", "")
    ).strip()
    return jsonify({"configured": bool(key), "public_key": key or None})


@accounts.get("/api/alerts")
@login_required
def alert_history():
    limit = request.args.get("limit", default=100, type=int)
    limit = min(max(limit or 100, 1), 100)
    entries = (
        AlertHistory.query.filter_by(user_id=current_user.id)
        .order_by(AlertHistory.created_at.desc())
        .limit(limit)
        .all()
    )
    return jsonify(
        {
            "alerts": [
                {
                    "id": entry.id,
                    "city": entry.city,
                    "category": entry.category,
                    "aqi": entry.aqi,
                    "message": entry.message,
                    "event_type": entry.event_type,
                    "previous_category": entry.previous_category,
                    "priority": entry.priority,
                    "scale": entry.scale,
                    "source": entry.source,
                    "pm25": entry.pm25,
                    "pm10": entry.pm10,
                    "reading_timestamp": (
                        entry.reading_timestamp.isoformat()
                        if entry.reading_timestamp
                        else None
                    ),
                    "created_at": entry.created_at.isoformat(),
                }
                for entry in entries
            ]
        }
    )
