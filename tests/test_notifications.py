"""
tests/test_notifications.py — Mixtape

Regression test for Issue #4: rating a song never notified the sharer.
"""

import pytest
from app import create_app, db
from models import User, Song
from services.notification_service import rate_song, get_notifications


@pytest.fixture
def app():
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


@pytest.fixture
def sharer_and_song(app):
    with app.app_context():
        sharer = User(username="sharer", email="sharer@example.com")
        rater = User(username="rater", email="rater@example.com")
        db.session.add_all([sharer, rater])
        db.session.flush()

        song = Song(title="Neon City", artist="Static Era", shared_by=sharer.id)
        db.session.add(song)
        db.session.commit()

        yield {"sharer": sharer, "rater": rater, "song": song}


def test_rating_a_song_notifies_the_sharer(app, sharer_and_song):
    """
    Rating a friend's shared song should create a 'song_rated' notification
    for the person who originally shared it. Before the fix, rate_song()
    never called create_notification, so this list stayed empty.
    """
    with app.app_context():
        sharer_id = sharer_and_song["sharer"].id
        rater_id = sharer_and_song["rater"].id
        song_id = sharer_and_song["song"].id

        rate_song(rater_id, song_id, 5)

        notifs = get_notifications(sharer_id)
        assert len(notifs) == 1
        assert notifs[0]["type"] == "song_rated"


def test_rating_your_own_song_does_not_notify_yourself(app, sharer_and_song):
    """Rating your own shared song should not generate a self-notification."""
    with app.app_context():
        sharer_id = sharer_and_song["sharer"].id
        song_id = sharer_and_song["song"].id

        rate_song(sharer_id, song_id, 4)

        notifs = get_notifications(sharer_id)
        assert len(notifs) == 0
