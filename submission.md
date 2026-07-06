# Mixtape Bug Hunt — Submission

## Codebase Map

**app.py** — Flask application factory (`create_app`). Configures SQLAlchemy
(defaulting to a local SQLite file), registers four blueprints
(`songs_bp`, `playlists_bp`, `users_bp`, `feed_bp`) under `/songs`,
`/playlists`, `/users`, `/feed`, and calls `db.create_all()` on startup.

**models.py** — Defines the five core entities: `User`, `Song`, `Playlist`,
`ListeningEvent`, `Rating`, `Notification`, plus a `Tag` model. Three
association tables handle many-to-many relationships: `friendships`
(symmetric self-join on `User`), `song_tags` (Song ↔ Tag), and
`playlist_entries` (Playlist ↔ Song, extended with `position`, `added_by`,
and `added_at` columns so playlist order and provenance are tracked
explicitly rather than relying on insertion order).

**routes/** — Thin Flask blueprints. Each route parses the request, calls
exactly one service function, and formats the JSON response. No business
logic lives here.
- `songs.py` — search, song detail, rate, listen
- `playlists.py` — create playlist, get playlist, get playlist songs, add song
- `users.py` — user detail, streak, notifications, mark-as-read
- `feed.py` — listening-now, activity feed

**services/** — All business logic. This is where the five bugs live.
- `streak_service.py` — updates `User.listening_streak` based on the gap
  between `now` and `User.last_listened_at`.
- `feed_service.py` — builds the "friends listening now" and general
  activity feeds from `ListeningEvent` rows, filtered to the user's
  friends via the `friendships` table.
- `search_service.py` — searches `Song` by title/artist substring.
- `notification_service.py` — creates `Notification` rows when a friend
  adds a user's song to a playlist or rates it, and retrieves/marks them.
- `playlist_service.py` — creates playlists and returns their songs
  ordered by `playlist_entries.position`.

**Data flow — a friend adds your song to a playlist:**
`POST /playlists/<id>/songs` (`routes/playlists.py`) → parses `song_id` and
`added_by` from the request body → calls
`notification_service.add_to_playlist(playlist_id, song_id, added_by)` →
that function loads the `Song`, `User`, and `Playlist`, appends the song to
`playlist.songs` (writing a `playlist_entries` row) and commits, then — if
the adder isn't the original sharer — calls `create_notification()` to
write a `Notification` row for `song.shared_by`. `GET /users/<id>/notifications`
later reads that row back out via `notification_service.get_notifications()`.

**Pattern noticed:** every route delegates to exactly one service call and
wraps it in a `try/except ValueError` → 400/404 JSON error. Services never
import from `routes/`, only from `models` and `app.db`, which keeps the
dependency direction one-way (routes → services → models).

---

## Root Cause Analysis

### Issue #1 — My listening streak keeps resetting

**How I reproduced it:** In a Python shell, called
`update_listening_streak()` twice on the same `User`: once with a Saturday
timestamp, then once with the following Sunday. Expected the streak to go
1 → 2. Instead it reset to 1.

**How I found the root cause:** Traced `record_listening_event()` →
`update_listening_streak()` in `streak_service.py`. The whole function is a
short `if/elif/else` on `days_since_last`, so I read each branch line by
line. The `elif` branch read
`elif days_since_last == 1 and today.weekday() != 6:` — the extra
`and today.weekday() != 6` clause was the only thing that could exclude an
otherwise-valid one-day gap from incrementing. Confirmed by checking that
`datetime.weekday()` returns `6` for Sunday.

**The root cause:** The increment branch only fired when the gap was
exactly one day *and* the current day wasn't Sunday. Because there's no
legitimate reason a one-day gap should ever be treated differently on a
Sunday, this condition was spurious — but its effect was that any user who
listened on a Saturday and then again on a Sunday fell through to the
`else` branch and had `listening_streak` reset to `1` instead of
incremented, even though they hadn't actually skipped a day.

**My fix and side-effect check:** Removed the `and today.weekday() != 6`
clause, leaving `elif days_since_last == 1:`. I checked the same-day
no-op branch (`days_since_last == 0`) and the skipped-day reset branch
(`days_since_last > 1`) — neither references `weekday()` at all, so
they're unaffected. `tests/test_streaks.py` already contains
`test_streak_increments_on_sunday`, which encodes exactly this scenario.

---

### Issue #2 — Friends Listening Now shows people from yesterday

**How I reproduced it:** Called `get_friends_listening_now()` for a user
whose friend had a `ListeningEvent` from 20 hours ago and no more recent
one. The stale event still showed up in the result.

**How I found the root cause:** `routes/feed.py` → `get_friends_listening_now`
in `feed_service.py`. The function filters events with
`ListeningEvent.listened_at >= cutoff`, where
`cutoff = datetime.now(timezone.utc) - RECENT_THRESHOLD`. `RECENT_THRESHOLD`
was defined at the top of the file as `timedelta(hours=24)`. The seed
data's own comments state that events "1–14 days ago... should NOT appear
in 'listening now' after fix," which confirmed the intended window was
much shorter than a full day.

**The root cause:** "Listening Now" is meant to show who's actively
listening at this moment, but the recency window used to define "now" was
24 hours — an entire day. Any friend who listened at any point in the
last day, including yesterday afternoon, passed the `>= cutoff` filter and
was shown as if they were listening right now.

**My fix and side-effect check:** Changed `RECENT_THRESHOLD` from
`timedelta(hours=24)` to `timedelta(minutes=30)`, matching the seed data's
own "within the past 30 minutes" comment for events that should appear.
I checked `get_activity_feed()` in the same file — it explicitly does not
use `RECENT_THRESHOLD` or `cutoff` at all (its docstring says it's "not
filtered by recency"), so the general activity feed is unaffected by this
change.

---

### Issue #3 — The same song keeps showing up twice in search

**How I reproduced it:** Called `search_songs("Crown Heights")` against a
song tagged with three tags (rap, hip-hop, boom bap). It returned the same
song three times — once per tag.

**How I found the root cause:** `routes/songs.py` → `search_songs()` in
`search_service.py`. The query was
`db.session.query(Song).outerjoin(song_tags, Song.id == song_tags.c.song_id).filter(...)`.
The `filter()` only checks `Song.title` and `Song.artist` — it never
references `song_tags` or `Tag` at all. That made the `outerjoin` clearly
unnecessary rather than a typo in the join condition, which is what made
me confident I'd found the actual cause rather than a symptom: a join to a
table you never filter or select from only exists to multiply rows.

**The root cause:** `song_tags` is a many-to-many association table with
one row per (song, tag) pair. Joining `Song` to `song_tags` produces one
result row per matching tag, not one row per song. A song with three tags
produced three joined rows, and since the query never deduplicated on
`Song.id`, `search_songs()` called `.to_dict()` on the same `Song` object
three times.

**My fix and side-effect check:** Removed the `outerjoin` to `song_tags`
entirely, since the query doesn't need it — `Song.tags` is already loaded
via the `lazy="subquery"` relationship defined on the model, so
`song.to_dict()` still correctly returns the tag list without the join. I
checked `get_song()` in the same file, which never joined `song_tags` to
begin with, so it needed no change, and re-read `Song.to_dict()` in
`models.py` to confirm `tags` is populated from the relationship, not from
anything the join was providing.

---

### Issue #4 — Notified for playlist adds but not for ratings

**How I reproduced it:** Called `rate_song()` on a friend's shared song,
then called `get_notifications()` for the sharer. The list stayed empty,
whereas doing the equivalent through `add_to_playlist()` produced a
notification.

**How I found the root cause:** Per the hint, I compared `add_to_playlist()`
and `rate_song()` in `notification_service.py` line by line, since both
functions represent "a friend did something to my song." `add_to_playlist()`
ends with an `if song.shared_by != added_by_user_id:` check followed by a
call to `create_notification(...)`. `rate_song()` has no equivalent block
at all — it validates the score, upserts the `Rating` row, commits, and
returns. There's no typo to find; the notification call is simply absent.

**The root cause:** This isn't a broken condition — it's a missing step.
Two service functions in the same module are supposed to follow the same
"do the thing, then notify the sharer" pattern, but `rate_song()` was
never given the second half of that pattern when it was written. Nothing
in `rate_song()` ever calls `create_notification()`, so no `Notification`
row is ever created for a rating event, regardless of who rated what.

**My fix and side-effect check:** Added a
`if song.shared_by != user_id:` guard after the commit in `rate_song()`
that calls `create_notification(user_id=song.shared_by, notification_type="song_rated", body=...)`,
mirroring `add_to_playlist()`'s guard against self-notification. I checked
that `rate_song()`'s existing upsert behavior (updating `existing.score` if
a `Rating` already exists) still runs unchanged before the new
notification logic, and added `tests/test_notifications.py` to cover both
the notify-on-rating case and the don't-notify-yourself case explicitly,
since no prior test touched this path at all.

---

### Issue #5 — The last song in a playlist never shows up

**How I reproduced it:** Created a playlist with 5 songs and called
`get_playlist_songs()`. It returned 4.

**How I found the root cause:** `routes/playlists.py` → `get_playlist_songs()`
in `playlist_service.py`. The query builds `songs` ordered correctly by
`playlist_entries.c.position`, then the return statement is
`return [song.to_dict() for song in songs[:-1]]`. The query itself was
correct — the slice on the already-correct, already-ordered list is what
dropped the final element. The function's own docstring even claims "This
function returns all songs in the playlist," which no longer matched what
the code actually did once I got to that line.

**The root cause:** `songs[:-1]` slices off the last element of the
ordered results list before returning it. Since the query already returns
songs in the correct playlist order, this slice always drops the highest-
position (most recently visible) song in every playlist, regardless of
size — a single-song playlist would return an empty list, and a 5-song
playlist returns 4.

**My fix and side-effect check:** Removed the `[:-1]` slice so the function
returns `songs` in full. I checked `create_playlist()` and `get_playlist()`
in the same file — neither touches the songs list, so they're unaffected —
and confirmed via `tests/test_playlists.py`'s
`test_playlist_returns_songs_in_order` that ordering itself (untouched by
this fix) still resolves to `Track 1..5` in position order, not just that
the count is now 5.

---

## Regression Test

Added `tests/test_notifications.py`, covering Issue #4. It asserts that
rating a friend's shared song produces exactly one `song_rated`
notification for the sharer, and that rating your own song produces zero
notifications. Neither case was covered by any existing test, so this is
the one fix where a regression test didn't already exist in the starter
repo.

## Commits (`bugfix/mixtape` branch)

```
19d5965 test: add regression test for missing song_rated notification
b1a8576 fix: stop truncating last song from playlist in get_playlist_songs
48a7055 fix: add missing song_rated notification in rate_song
d2371d0 fix: remove song_tags join causing duplicate search results for multi-tag songs
3629d8a fix: narrow listening-now window from 24h to 30min in feed_service
ef6cd38 fix: remove incorrect Sunday guard blocking streak increments in streak_service
4fa5b76 chore: initial import of Mixtape starter
```

## AI Usage

- Used AI to trace the call chain for "a friend adds your song to a
  playlist" before writing the codebase map — gave it `routes/playlists.py`
  and `services/notification_service.py` and asked it to walk through
  which functions get called in order. It correctly traced
  route → `add_to_playlist` → `create_notification`, which I then verified
  myself by re-reading the files rather than taking the summary at face
  value.
- For Issue #1, asked AI what `datetime.weekday()` returns for each day of
  the week, since I wasn't sure off the top of my head whether Sunday was
  `0` or `6`. It said `6`, which I confirmed against Python's own docs
  before concluding the `!= 6` check was excluding Sundays specifically.
- For Issue #3, I asked AI to explain what an `outerjoin` to an
  association table does to result row counts when the join column isn't
  in the `SELECT` or `filter`. Its first answer was generic ("joins can
  cause duplicate rows") and didn't specifically confirm it applied to
  this query, so I had to isolate `search_songs()` in a Python shell and
  print `len(results)` before/after removing the join myself to be sure
  that was actually the mechanism, rather than trusting the general
  explanation.
- Did not use AI to locate Issues #2, #4, or #5 — those were found by
  directly comparing the code to the README's described behavior and, for
  #4, by comparing two functions line by line per the assignment hint.
