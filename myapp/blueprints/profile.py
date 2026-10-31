"""
Arcology - Profile Blueprint

User profile management: change password and manage API application keys.
"""

from flask import Blueprint, abort, flash, render_template
from flask_login import current_user, login_required
from flask_wtf import FlaskForm
from wtforms import PasswordField, SelectField, StringField
from wtforms.validators import DataRequired, EqualTo, Length
from ..database import ApiKey, ApiKeyPermission, UserPermission
from ..enums import api_key_permission_choices
from ..extensions import db
from ..utils.api_keys import set_pending_api_key, take_pending_api_key
from ..utils.web_forms import flash_form_errors, redirect_local

ROUTENAME = __name__.replace('.', '_')

blueprint = Blueprint(ROUTENAME, __name__, url_prefix='/profile', template_folder='../templates')


def init_app(app):
    """Profile blueprint init (menu link is via username in navbar)."""
    pass


def _route_redirect(endpoint: str, **values):
    """Redirect to a local profile endpoint."""
    return redirect_local(ROUTENAME, endpoint, **values)


# =============================================================================
# Forms
# =============================================================================

class ChangePasswordForm(FlaskForm):
    current_password = PasswordField('Current Password', validators=[DataRequired()])
    new_password     = PasswordField('New Password',     validators=[
        DataRequired(),
        Length(min=12, message='Password must be at least 12 characters.'),
    ])
    confirm_password = PasswordField('Confirm New Password', validators=[
        DataRequired(),
        EqualTo('new_password', message='Passwords must match.'),
    ])


class CreateKeyForm(FlaskForm):
    name       = StringField('Key Name', validators=[DataRequired(), Length(max=100)])
    permission = SelectField('Permission', coerce=str)


# =============================================================================
# Routes
# =============================================================================

@blueprint.route('/')
@login_required
def index():
    pwd_form = ChangePasswordForm()
    key_form = None

    if current_user.can_use_api:
        key_form = CreateKeyForm()
        key_form.permission.choices = dict(_permission_choices())

    keys = (
        ApiKey.query
        .filter_by(user_id=current_user.id, is_active=True)
        .order_by(ApiKey.created_at.desc())
        .all()
    ) if current_user.can_use_api else []

    return render_template('profile/index.html',
        pwd_form=pwd_form,
        key_form=key_form,
        keys=keys,
    )


@blueprint.route('/change-password', methods=['POST'])
@login_required
def change_password():
    if current_user.oidc_managed:
        abort(403)
    form = ChangePasswordForm()
    if form.validate_on_submit():
        if not current_user.checkPassword(form.current_password.data):
            flash('Current password is incorrect.', 'error')
            return _route_redirect('index')
        current_user.setPassword(form.new_password.data)
        db.session.commit()
        flash('Password changed successfully.', 'success')
    else:
        flash_form_errors(form)
    return _route_redirect('index')


@blueprint.route('/keys/create', methods=['POST'])
@login_required
def create_key():
    if not current_user.can_use_api:
        abort(403)

    form = CreateKeyForm()
    form.permission.choices = dict(_permission_choices())

    if form.validate_on_submit():
        try:
            permission = ApiKeyPermission(form.permission.data)
        except ValueError:
            flash('Invalid permission level.', 'error')
            return _route_redirect('index')

        # Ensure the requested permission doesn't exceed the user's own level
        if not _key_permission_allowed(permission):
            flash('Permission level exceeds your account access.', 'error')
            return _route_redirect('index')

        key, raw_key = ApiKey.create(
            user_id=current_user.id,
            name=form.name.data,
            permission=permission,
        )
        db.session.add(key)
        db.session.commit()

        # Store the raw key against the owning user for one-time display, then redirect
        set_pending_api_key(current_user.id, raw_key)
        return _route_redirect('key_created')

    flash_form_errors(form)
    return _route_redirect('index')


@blueprint.route('/keys/created')
@login_required
def key_created():
    raw_key = take_pending_api_key(current_user.id)
    if not raw_key:
        abort(404)
    return render_template('profile/key_created.html', raw_key=raw_key)


@blueprint.route('/keys/<int:key_id>/revoke', methods=['POST'])
@login_required
def revoke_key(key_id):
    key = db.get_or_404(ApiKey, key_id)
    if key.user_id != current_user.id:
        abort(403)
    key.is_active = False
    db.session.commit()
    flash(f'Key "{key.name}" revoked.', 'success')
    return _route_redirect('index')


# =============================================================================
# Helpers
# =============================================================================

def _permission_choices() -> list[tuple[str, str]]:
    """
    Return SelectField choices for API key permission, limited to what
    the current user's own permission level allows.
    """
    all_choices = api_key_permission_choices()
    if current_user.permission == UserPermission.READ_ONLY:
        # read-only users can only create read-only keys
        return all_choices[:1]
    # read-write users can create keys at any level
    return all_choices

def _key_permission_allowed(permission: ApiKeyPermission) -> bool:
    """Return True if the current user is allowed to create a key at this level."""
    if current_user.permission == UserPermission.READ_ONLY:
        return permission == ApiKeyPermission.READ_ONLY
    return True  # READ_WRITE users can create any level

# vim: ts=4 sw=4 et
