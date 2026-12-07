from datetime import datetime, timezone

from flask import Blueprint, g, request, session, flash, make_response, render_template, redirect, url_for

from .. import accounts, csrf, db, helpers
from ..access import safe_next

auth = Blueprint('auth', __name__)


@auth.route("/login", methods=['GET', 'POST'])
def login():

    next_url = safe_next(request.values.get('next'))

    if g.user:
        return redirect(next_url or url_for('store.root'))

    if request.method == 'GET':
        return render_template("auth/login.html", next_url=next_url)

    email = request.form.get('email', '').strip().lower()
    password = request.form.get('password')

    def fail(message):
        flash(message, "danger")
        return redirect(url_for('.login', next=next_url))

    if not email or not password:
        return fail("Missing parameters!")

    user = db.check_credentials(email, password)

    if not user:
        return fail("Invalid credentials!")

    if not user['confirmed']:
        return fail("Please confirm your email!")

    token = db.create_session(user['id'])
    session.clear()
    session.permanent = True
    session['token'] = token

    flash("Logged in!", "success")
    return redirect(next_url or url_for('store.root'))


@auth.route("/register", methods=['GET', 'POST'])
def register():

    if g.user:
        return redirect(url_for('store.root'))

    if request.method == 'GET':
        return render_template("auth/register.html")

    email = request.form.get('email', '')
    username = request.form.get('username')
    password = request.form.get('password')

    def fail(message):
        flash(message, "danger")
        return redirect(url_for('.register'))

    errors = accounts.validate_registration(email, username, password)
    if errors:
        return fail(errors[0][1])

    try:
        user = accounts.register(email, username, password)
    except accounts.AccountExists as e:
        return fail("Username already taken." if e.field == 'username' else "Account already exists.")

    confirm_url = helpers.external_url_for('auth.confirm', token=user['confirmation_token'])
    try:
        accounts.send_confirmation(user, confirm_url)
    except accounts.MailFailed:
        return fail("Could not send the confirmation email. Please try again later.")

    flash("Account created! Please confirm your email.", "success")
    return render_template("auth/confirm.html")


@auth.route("/confirm/<token>")
def confirm(token):

    user = db.check_confirmation_token(token)

    if not user or user['confirmation_token_expires_at'] < datetime.now(timezone.utc):
        flash("The confirmation link is invalid or has expired.", "danger")
    else:
        db.confirm_user(user['id'])
        flash("You have confirmed your account. Thanks!", "success")

    return render_template("auth/confirm.html")


RESET_REQUESTED = ("If an account with that e-mail address exists, we've sent it a link to reset the password. "
                   "It works for an hour.")


@auth.route("/forgot_password", methods=['GET', 'POST'])
def forgot_password():

    if g.user:
        return redirect(url_for('.profile'))

    if request.method == 'GET':
        return render_template("auth/forgot_password.html")

    email = request.form.get('email', '')
    if not accounts.normalize_email(email):
        flash(accounts.MISSING, "danger")
        return redirect(url_for('.forgot_password'))

    # The same answer whether or not a mail went out.
    accounts.request_password_reset(
        email, lambda token: helpers.external_url_for('auth.reset_password', token=token))
    flash(RESET_REQUESTED, "success")
    return redirect(url_for('.login'))


@auth.route("/reset_password/<token>", methods=['GET', 'POST'])
def reset_password(token):

    if not db.password_reset_valid(token):
        flash("The password reset link is invalid or has expired. You can ask for a new one.", "danger")
        return redirect(url_for('.forgot_password'))

    if request.method == 'POST':
        new_password = request.form.get('new_password')
        if not new_password:
            flash(accounts.MISSING, "danger")
        elif accounts.password_too_long(new_password):
            flash(accounts.PASSWORD_TOO_LONG, "danger")
        elif new_password != request.form.get('new_password_confirm'):
            flash("Passwords don't match!", "danger")
        elif db.reset_password(token, new_password) is None:
            # Used or expired since the check above.
            flash("The password reset link is invalid or has expired. You can ask for a new one.", "danger")
            return redirect(url_for('.forgot_password'))
        else:
            # Every session of the account is gone, this browser's too.
            session.pop('token', None)
            flash("Password changed! Log in with your new password.", "success")
            return redirect(url_for('.login'))
        return redirect(url_for('.reset_password', token=token))

    response = make_response(render_template("auth/reset_password.html", token=token))
    # The token is in the URL: don't hand it to other sites in Referer.
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


@auth.route("/change_password", methods=['POST'])
def change_password():

    current_password = request.form.get('current_password')
    new_password = request.form.get('new_password')

    if not g.user:
        return redirect(url_for('store.root'))

    if not current_password or not new_password:
        flash("Fill in the form!", "danger")
        return render_template("auth/profile.html")

    if len(new_password.encode('utf-8')) > 72:
        flash("Password must be at most 72 bytes in UTF-8.", "danger")
        return render_template("auth/profile.html")

    if new_password != request.form.get('new_password_confirm'):
        flash("Passwords don't match!", "danger")
        return render_template("auth/profile.html")

    if not db.check_credentials(g.user['email'], current_password):
        flash("Wrong current password!", "danger")
        return render_template("auth/profile.html")

    db.change_password(g.user['id'], new_password, current_token=session.get('token'))
    flash("Password changed!", "success")

    return render_template("auth/profile.html")


@auth.route("/profile")
def profile():
    if not g.user:
        return redirect(url_for('.login'))

    return render_template("auth/profile.html")


@auth.route("/profile/ratings")
def ratings():
    if not g.user:
        return redirect(url_for('.login'))

    ratings, pages, out_of_range = helpers.paginate(
        lambda offset, limit: db.get_user_ratings(g.user['id'], offset, limit))

    if out_of_range:
        return out_of_range

    return render_template("auth/ratings.html", ratings=ratings, pages=pages)


@auth.route("/logout")
def logout():
    if not g.user:
        return redirect(url_for('.login'))

    if not csrf.is_valid(request.args.get(csrf.FIELD_NAME)):
        return redirect(url_for('.profile'))

    db.delete_session(session.get('token'))
    session.pop('token', None)

    flash("Logged out!", "success")
    return redirect(url_for('store.root'))
