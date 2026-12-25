"""CSRF-protected website forms."""

from wtforms import BooleanField, PasswordField, SelectField, StringField, SubmitField
from wtforms.validators import DataRequired, EqualTo, Length, Optional, Regexp
from flask_wtf import FlaskForm

from models import ALERT_FREQUENCIES, SENSITIVITY_CATEGORIES

SENSITIVITY_CHOICES = [("", "No preference selected")] + list(
    SENSITIVITY_CATEGORIES.items()
)
ALERT_FREQUENCY_CHOICES = list(ALERT_FREQUENCIES.items())
try:
    from wtforms import SelectChoice
except ImportError:
    pass
else:
    SENSITIVITY_CHOICES = [
        SelectChoice(value, label) for value, label in SENSITIVITY_CHOICES
    ]
    ALERT_FREQUENCY_CHOICES = [
        SelectChoice(value, label) for value, label in ALERT_FREQUENCY_CHOICES
    ]


EMAIL_VALIDATOR = Regexp(
    r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
    message="Enter a valid email address.",
)


class RegistrationForm(FlaskForm):
    email = StringField(
        "Email",
        validators=[DataRequired(), Length(max=255), EMAIL_VALIDATOR],
        filters=[lambda value: value.strip() if isinstance(value, str) else value],
        render_kw={"autocomplete": "email", "type": "email"},
    )
    password = PasswordField(
        "Password",
        validators=[DataRequired(), Length(min=12, max=128)],
        render_kw={"autocomplete": "new-password"},
    )
    confirm_password = PasswordField(
        "Confirm password",
        validators=[DataRequired(), EqualTo("password", message="Passwords must match.")],
        render_kw={"autocomplete": "new-password"},
    )
    submit = SubmitField("Create account")


class LoginForm(FlaskForm):
    email = StringField(
        "Email",
        validators=[DataRequired(), Length(max=255), EMAIL_VALIDATOR],
        filters=[lambda value: value.strip() if isinstance(value, str) else value],
        render_kw={"autocomplete": "email", "type": "email"},
    )
    password = PasswordField(
        "Password",
        validators=[DataRequired(), Length(max=128)],
        render_kw={"autocomplete": "current-password"},
    )
    submit = SubmitField("Sign in")


class ProfileForm(FlaskForm):
    city = StringField(
        "City",
        validators=[Optional(), Length(max=120)],
        filters=[lambda value: value.strip() if isinstance(value, str) else value],
        render_kw={"autocomplete": "address-level2", "maxlength": "120"},
    )
    sensitivity_category = SelectField(
        "Sensitivity preference",
        choices=SENSITIVITY_CHOICES,
        validators=[Optional()],
    )
    notifications_enabled = BooleanField(
        "Enable air quality notifications",
        default=False,
    )
    alert_frequency = SelectField(
        "Alert frequency",
        choices=ALERT_FREQUENCY_CHOICES,
        default="immediate",
        validators=[DataRequired()],
    )
    notify_on_improvement = BooleanField(
        "Notify me when air quality improves",
        default=False,
    )
    submit = SubmitField("Save preferences")


class NotificationSettingsForm(FlaskForm):
    notifications_enabled = BooleanField(
        "Enable air quality notifications",
        default=False,
    )
    alert_frequency = SelectField(
        "Alert frequency",
        choices=ALERT_FREQUENCY_CHOICES,
        default="immediate",
        validators=[DataRequired()],
    )
    notify_on_improvement = BooleanField(
        "Notify me when air quality improves",
        default=False,
    )
    submit = SubmitField("Save notification settings")
