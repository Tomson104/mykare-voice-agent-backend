"""Tests for the SQLite data layer."""

import importlib
import os

import pytest


@pytest.fixture()
def db(tmp_path):
    """Fresh database in a temp file for each test."""
    os.environ["VOICE_AGENT_DB"] = str(tmp_path / "test.db")
    import db as db_module

    importlib.reload(db_module)  # pick up the new DB_PATH
    db_module.init_db()
    return db_module


def test_book_and_retrieve(db):
    appt = db.book_appointment("5551234567", "Alex", "2026-06-22", "09:00", "checkup")
    assert appt["status"] == "booked"
    appts = db.get_appointments("5551234567")
    assert len(appts) == 1
    assert appts[0]["time"] == "09:00"


def test_double_booking_blocked(db):
    db.book_appointment("5551111111", "A", "2026-06-22", "09:00", "x")
    with pytest.raises(db.DoubleBookingError):
        db.book_appointment("5552222222", "B", "2026-06-22", "09:00", "y")


def test_cancel_frees_the_slot(db):
    appt = db.book_appointment("5551111111", "A", "2026-06-22", "09:00", "x")
    assert "09:00" not in db.get_available_slots("2026-06-22")
    assert db.cancel_appointment(appt["id"], "5551111111") is True
    # Slot is free again, and a different user can now book it.
    assert "09:00" in db.get_available_slots("2026-06-22")
    db.book_appointment("5552222222", "B", "2026-06-22", "09:00", "y")


def test_modify_moves_slot(db):
    appt = db.book_appointment("5551111111", "A", "2026-06-22", "09:00", "x")
    moved = db.modify_appointment(appt["id"], "5551111111", "2026-06-22", "10:00")
    assert moved["time"] == "10:00"
    assert "09:00" in db.get_available_slots("2026-06-22")


def test_fetch_slots_excludes_booked(db):
    db.book_appointment("5551111111", "A", "2026-06-22", "09:00", "x")
    slots = db.get_available_slots("2026-06-22")
    assert "09:00" not in slots
    assert "10:00" in slots
