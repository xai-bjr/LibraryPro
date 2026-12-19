from functools import wraps

from flask import flash, g, redirect, url_for


def login_required(view):
    @wraps(view)
    def wrapped_view(**kwargs):
        if g.get("user") is None:
            flash("Please sign in to continue.", "warning")
            return redirect(url_for("librarypro.login"))
        return view(**kwargs)
    return wrapped_view


def roles_required(*roles):
    def decorator(view):
        @wraps(view)
        def wrapped_view(**kwargs):
            if g.get("user") is None:
                flash("Please sign in to continue.", "warning")
                return redirect(url_for("librarypro.login"))
            if g.user["role"] not in roles:
                flash("You do not have permission to perform that action.", "error")
                return redirect(url_for("librarypro.dashboard"))
            return view(**kwargs)
        return wrapped_view
    return decorator
