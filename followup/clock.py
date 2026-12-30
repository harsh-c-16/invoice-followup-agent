"""The agent's own clock. It runs faster than real time so a 7-day playbook takes minutes.

Agent time = anchor + (real time since anchor) * speed. Pausing, jumping or changing
the speed sets a new anchor.
"""
import time
from datetime import datetime, timedelta

from . import config, db

REAL_TIME = 86400


def _state(conn):
    return (datetime.fromisoformat(db.get(conn, "clock_agent")), float(db.get(conn, "clock_real")),
            float(db.get(conn, "day_seconds")), db.get(conn, "paused") == "1")


def init(conn):
    with conn:
        if db.get(conn, "clock_agent") is None:
            start(conn)
        elif float(db.get(conn, "day_seconds")) < REAL_TIME:
            # At demo speed a night with the app off would be months of agent time,
            # so carry on from where it stopped.
            _anchor(conn, datetime.fromisoformat(db.get(conn, "last_seen", db.get(conn, "clock_agent"))))


def start(conn):
    # 9 am, paused: nothing is sent until someone presses Start
    _anchor(conn, datetime.fromisoformat(config.START_DATE).replace(hour=9))
    db.put(conn, "day_seconds", config.DAY_SECONDS)
    db.put(conn, "paused", 1)


def _anchor(conn, agent_time):
    db.put(conn, "clock_agent", agent_time.isoformat())
    db.put(conn, "clock_real", time.time())


def now(conn):
    return at(conn, time.time())


def at(conn, real_ts):
    """Agent time at a real moment, e.g. when an email arrived."""
    anchor, real, day_seconds, paused = _state(conn)
    if paused:
        return anchor
    elapsed = max(0, min(real_ts, time.time()) - real)
    return anchor + timedelta(days=elapsed / day_seconds)


def real_time(conn):
    return float(db.get(conn, "day_seconds")) >= REAL_TIME


def paused(conn):
    return db.get(conn, "paused") == "1"


def set_paused(conn, value):
    _anchor(conn, now(conn))
    db.put(conn, "paused", int(value))


def set_speed(conn, day_seconds):
    _anchor(conn, now(conn))
    db.put(conn, "day_seconds", day_seconds)


def jump(conn, to):
    if to > now(conn):
        _anchor(conn, to)


def remember(conn):
    db.put(conn, "last_seen", now(conn).isoformat())
