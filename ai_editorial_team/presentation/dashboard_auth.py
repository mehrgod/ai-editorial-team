"""Native Google sign-in and server-side authorization for the admin dashboard."""

from collections.abc import Mapping
import re
from time import time
from urllib.parse import urlsplit

import streamlit as st
from streamlit.errors import StreamlitAPIException, StreamlitSecretNotFoundError


ACCESS_DENIED = (
    "Access denied. This dashboard is restricted to authorized administrators."
)
GOOGLE_METADATA_URL = "https://accounts.google.com/.well-known/openid-configuration"


def _configured_admin_email() -> str | None:
    """Validate configuration without exposing its values or exception details."""
    try:
        auth = st.secrets["auth"]
        admin = st.secrets["admin"]
        if not isinstance(auth, Mapping) or not isinstance(admin, Mapping):
            return None
        for key in ("redirect_uri", "cookie_secret", "client_id", "client_secret"):
            value = auth.get(key)
            if (
                not isinstance(value, str)
                or not value.strip()
                or value.startswith(("YOUR_", "GENERATED_"))
            ):
                return None
        if auth.get("server_metadata_url") != GOOGLE_METADATA_URL:
            return None
        redirect = urlsplit(auth["redirect_uri"])
        if (
            redirect.scheme not in {"http", "https"}
            or not redirect.hostname
            or redirect.path != "/oauth2callback"
            or redirect.query
            or redirect.fragment
            or redirect.username
            or redirect.password
        ):
            return None
        # Accessing port also rejects malformed or out-of-range ports.
        redirect.port
        email = admin.get("email")
        if not isinstance(email, str) or not re.fullmatch(
            r"[^@\s]+@[^@\s]+\.[^@\s]+", email
        ):
            return None
        return email
    except (KeyError, TypeError, ValueError, StreamlitSecretNotFoundError):
        return None


def _authorized_email(
    user: Mapping[str, object], admin_email: str | None, *, now: float
) -> str | None:
    """Check Streamlit's verified claims; never accept identity from session state."""
    if user.get("is_logged_in") is not True or user.get("email_verified") is not True:
        return None
    if user.get("iss") not in ("https://accounts.google.com", "accounts.google.com"):
        return None
    email = user.get("email")
    if not isinstance(email, str) or not admin_email:
        return None
    if email.casefold() != admin_email.casefold():
        return None
    expires_at = user.get("exp")
    if (
        isinstance(expires_at, bool)
        or not isinstance(expires_at, (int, float))
        or not now < expires_at < float("inf")
    ):
        return None
    return email


def clear_admin_session_state() -> None:
    """Remove admin task, action, form, and history state, keeping public selections."""
    for key in list(st.session_state):
        if isinstance(key, str) and (
            key.startswith(
                (
                    "admin_",
                    "run_now_",
                    "current_task_",
                    "schedule_",
                    "previous_posts_",
                    "FormSubmitter:schedule_time_form-",
                )
            )
            or key == "refresh_task_status_button"
        ):
            del st.session_state[key]


def logout_admin() -> None:
    clear_admin_session_state()
    try:
        st.logout()
    except (StreamlitAPIException, StreamlitSecretNotFoundError):
        st.error("Sign-out is unavailable. Please close this browser session.")
    st.stop()


def _login() -> None:
    if _configured_admin_email() is None:
        st.error("Google sign-in is not configured correctly.")
        st.stop()
    try:
        st.login()
    except (StreamlitAPIException, StreamlitSecretNotFoundError):
        st.error("Google sign-in is unavailable. Please try again later.")
    st.stop()


def require_admin(*, rerun_on_denial: bool = False) -> str:
    """Stop unauthorized pages and callbacks before they read data or act on AWS."""
    admin_email = _configured_admin_email()
    try:
        email = _authorized_email(st.user, admin_email, now=time())
        logged_in = st.user.get("is_logged_in") is True
    except (KeyError, TypeError, ValueError, StreamlitSecretNotFoundError):
        email = None
        logged_in = False
    if email is not None:
        return email

    clear_admin_session_state()
    if rerun_on_denial:
        # Discard a partially rendered admin page before showing the denial page.
        st.rerun()
    st.title("Admin Dashboard")
    if logged_in:
        st.error(ACCESS_DENIED)
        st.button("Log out", key="admin_logout", on_click=logout_admin)
    else:
        st.info("Sign in with your authorized Google account to access this dashboard.")
        st.button(
            "Sign in with Google",
            key="admin_login",
            on_click=_login,
            disabled=admin_email is None,
        )
        if admin_email is None:
            st.error("Google sign-in is not configured correctly.")
    st.stop()
