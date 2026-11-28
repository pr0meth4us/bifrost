"""Attempt limits in Redis, keyed by account/code rather than IP.

finance-web and EDCORE call the auth API server-side, so all their users share one
source IP: a per-IP limit would lock every one of them out together. Counting
failures per identifier stops guessing one account's password or code from
any number of IPs.

ponytail: fails open when Redis is down (login availability beats lockout);
per-IP limits for credential stuffing need the apps to forward the end-user IP.
"""
from flask import jsonify, render_template, request


class RateLimited(Exception):
    """Raised when a key is over its limit; the app returns 429."""


def _redis():
    from .. import redis_client
    return redis_client


def client_ip():
    """The hop our own proxy appended. Earlier X-Forwarded-For entries are client-written."""
    xff = request.headers.get('X-Forwarded-For', '')
    return xff.split(',')[-1].strip() or request.remote_addr


def hit(key, limit, window):
    """Count one event under `key`. True once it has happened more than `limit` times in `window` s."""
    r = _redis()
    if not r:
        return False
    try:
        n = r.incr(f"rl:{key}")
        if n == 1:
            r.expire(f"rl:{key}", window)
        return n > limit
    except Exception:
        return False


def check(key, limit):
    """Raise RateLimited if `key` is already at its limit (without counting a new event)."""
    r = _redis()
    if not r:
        return
    try:
        if int(r.get(f"rl:{key}") or 0) >= limit:
            raise RateLimited(key)
    except RateLimited:
        raise
    except Exception:
        return


def register(app):
    """Turn RateLimited into a 429: JSON for API callers, the error page for browsers."""
    @app.errorhandler(RateLimited)
    def _too_many(_e):
        msg = "Too many attempts. Please wait a few minutes and try again."
        if '/api/' in request.path or request.is_json:
            return jsonify({"error": msg}), 429
        return render_template('auth/error.html', error=msg), 429
