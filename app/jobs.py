"""Scheduled tasks, run by timers on the server (see "Scheduled tasks" in the README):

  backup        scripts/backup.sh, hourly: the 30-day version history of everything
  media-sync    every 6 hours: fetch every connected account's playlists and subscriptions (import only; pushing
                changes stays a thing the user starts), in small batches and within the services' limits.
                Playlists Stash does not have yet are read first, the newest published first; the rest are
                read least-recently-fetched first so the batch still covers the library. YouTube channels
                are looked up for their newest upload about once a day
  duplicates    daily: tag the later copies of the same address "duplicate", never the oldest one
  youtube-push  daily, after YouTube's quota reset: playlist additions first, then pending
                subscribes and unsubscribes (subscribes before unsubscribes), and only after those are done
                the video removals and the deletions of playlists marked for it. Katsottavaksi myöhemmin's
                additions go first. At most PUSH_BATCH writes a run, each 50 of the day's 10 000 units.
                A Testing refresh token dies after 7 days: ntfy topic STASH_NTFY_TOPIC hears once the day
                before, once when a job actually gets "expired or revoked", and once when it works again.

    .venv/bin/python -m app.cli job media-sync
    .venv/bin/python -m app.cli job duplicates
    .venv/bin/python -m app.cli job youtube-push
    .venv/bin/python -m app.cli job spotify-push   # the same order for Spotify, additions before removals: SPOTIFY_BATCH calls, one a second
    .venv/bin/python -m app.cli jobs            # when each task last ran, and whether it is overdue

Each run leaves a record in the config table (job:<name>); the web UI warns administrators when a task has not
run within its expected interval, which is how a missing or broken timer shows up.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import traceback
from pathlib import Path

from . import db

# name -> (hours after which the task counts as overdue, what it is), for the warning in the UI
JOBS = {
    "backup": (3, "hourly database backup (30 days of versions)"),
    "media-sync": (14, "fetching playlists and subscriptions every 6 hours"),
    "duplicates": (28, "daily duplicate tagging"),
    "youtube-push": (28, "daily batch of playlist changes to YouTube, within its quota"),
    "spotify-push": (28, "daily batch of playlist changes to Spotify, a few calls a day"),
}
PUSH_BATCH = 160             # writes to YouTube per youtube-push run: 8 000 of the day's 10 000 quota units
SUBSCRIPTION_SHARE = 40      # kept for older notes; the push now sends subscription changes after additions and before any removal, within the same batch
SPOTIFY_BATCH = 60           # calls to Spotify per spotify-push run (a hundred tracks each at most)
SPOTIFY_PACE = 1.0           # seconds between those calls
PLAYLIST_BATCH = 40          # playlists whose songs are read per account and service in one run
ACTIVITY_BATCH = 200         # YouTube channels whose newest upload is looked up per account in one run (1 quota unit each)
ACTIVITY_EVERY = 24 * 3600   # a channel is looked up again after this
PAUSE_BETWEEN = 5            # seconds between accounts and services, to spread the requests
YOUTUBE_TOKEN_LIFE = 7 * 86400   # Google OAuth Testing refresh tokens die 7 days after consent
YOUTUBE_TOKEN_WARN = 6 * 86400   # one ntfy the day before, so the morning push is not the first sign
_TOKEN_DEAD = re.compile(r"expired or revoked|invalid_grant", re.I)


def _is_job_failure(code: str) -> bool:
    """A pause the service asked for is not a broken timer. Spotify's premium-owner refusal is one of them:
    it lifts on its own, and the next run tries again. The text stays in the task's summary."""
    if code.startswith("rate_limited"):
        return False
    return "Active premium subscription required for the owner of the app" not in code


def _send_ntfy(title: str, message: str, priority: int = 4, tags: str = "warning") -> bool:
    """Publish on the local ntfy. True when the post was accepted, or when STASH_NTFY=off (the test
    suite) skips it on purpose. False when the binary is missing or ntfy refuses the post: the caller
    then leaves the alert unsent so the next run tries again. A refused post does not fail the job."""
    if os.environ.get("STASH_NTFY") == "off":
        return True
    binary = os.environ.get("STASH_NTFY_SEND") or str(Path.home() / "bin" / "ntfy-send")
    if not Path(binary).is_file():
        print(f"ntfy: {binary} is missing; not sent: {title}", file=sys.stderr)
        return False
    topic = os.environ.get("STASH_NTFY_TOPIC", "").strip() or "stash-jobs"
    try:
        result = subprocess.run([binary, topic, title, message, str(priority), tags],
                                check=False, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"ntfy: {e}", file=sys.stderr)
        return False
    if result.returncode != 0:
        print(f"ntfy: {binary} exited {result.returncode}; not sent: {title}", file=sys.stderr)
        return False
    return True


def _notify(send, title: str, message: str, priority: int, tags: str) -> bool:
    """False only when the sender reports that ntfy did not accept the post. An older sender that
    returns nothing still counts as sent."""
    return send(title, message, priority, tags) is not False


def youtube_auth_alert(con, summary: str, *, saw_youtube: bool, send=_send_ntfy) -> str | None:
    """One ntfy when the YouTube refresh token is dead, one the day before its 7 days run out, and one
    when a later YouTube read or push succeeds. Repeating the same state sends nothing. A failed post
    leaves the state unchanged so the next YouTube run tries again. saw_youtube is true only when this
    run talked to YouTube without a dead token, so a Spotify-only success cannot clear the alert.
    Returns the action taken: dead, soon, recovered, or None."""
    state = db.get_config(con, "alert:youtube-token", "") or ""
    if _TOKEN_DEAD.search(summary):
        if state == "dead":
            return None
        origin = os.environ.get("STASH_ORIGIN", "http://localhost:8003").rstrip("/")
        if not _notify(send, "Stash: YouTube-avain vanhentunut",
                       "YouTube hylkäsi avaimen (expired or revoked). Yhdistä uudelleen: "
                       f"{origin}/#/playlists — YouTube, Yhdistä uudelleen. "
                       "Lähetykset ja medialuku ovat seis kunnes niin tehdään.",
                       4, "warning"):
            return None
        db.set_config(con, "alert:youtube-token", "dead")
        return "dead"
    if not saw_youtube:
        return None
    recovered = False
    if state == "dead":
        if not _notify(send, "Stash: YouTube-avain toimii taas",
                       "YouTube-yhteys onnistui. Lähetykset ja medialuku jatkuvat.",
                       3, "white_check_mark"):
            return None
        db.set_config(con, "alert:youtube-token", "")
        state = ""
        recovered = True
    granted = int(db.get_config(con, "youtube_token_at", "0") or 0)
    if not recovered and granted and state != "soon" and db.now() - granted >= YOUTUBE_TOKEN_WARN:
        dies = time.strftime("%Y-%m-%d %H:%M", time.localtime(granted + YOUTUBE_TOKEN_LIFE))
        if not _notify(send, "Stash: YouTube-avain vanhenee pian",
                       f"Testitilan avain vanhenee noin {dies}. Yhdistä uudelleen Stashin soittolistoissa "
                       "(YouTube, Yhdistä uudelleen) ennen sitä, niin aamun lähetys ei jää väliin.",
                       4, "warning"):
            return None
        db.set_config(con, "alert:youtube-token", "soon")
        return "soon"
    return "recovered" if recovered else None


def _saw_youtube(lines: list[str]) -> bool:
    """True when this run has a YouTube line and none of them is a dead refresh token."""
    yt = [ln for ln in lines if "/youtube" in ln]
    return bool(yt) and not any(_TOKEN_DEAD.search(ln) for ln in yt)


def record(con, name: str, ok: bool, summary: str) -> None:
    t = db.now()
    previous = json.loads(db.get_config(con, f"job:{name}", "{}") or "{}")
    data = {"last_run": t, "last_ok": t if ok else previous.get("last_ok"), "ok": ok, "summary": summary[:2000]}
    db.set_config(con, f"job:{name}", json.dumps(data, ensure_ascii=False))


def newest_backup() -> int | None:
    folder = Path(os.environ.get("STASH_BACKUP_DIR") or db.DATA / "backups")
    try:
        times = [p.stat().st_mtime for p in folder.glob("stash-*.db.zst")]
    except OSError:
        return None
    return int(max(times)) if times else None


def status(con) -> list[dict]:
    """Every task with when it last ran well and whether it is overdue."""
    out, t = [], time.time()
    for name, (hours, what) in JOBS.items():
        if name == "backup":
            last = newest_backup()
            data = {"last_run": last, "last_ok": last, "ok": last is not None, "summary": ""}
        else:
            data = json.loads(db.get_config(con, f"job:{name}", "{}") or "{}")
        last_ok = data.get("last_ok")
        out.append({"name": name, "what": what, "every_hours": hours, "last_run": data.get("last_run"),
                    "last_ok": last_ok, "ok": bool(data.get("ok")), "summary": data.get("summary", ""),
                    "overdue": not last_ok or t - last_ok > hours * 3600})
    return out


def _users(con, sql: str):
    from .main import Ctx

    return [Ctx(con, r) for r in con.execute(sql).fetchall()]


def media_sync() -> dict:
    """Import only: playlists and subscriptions of every account with a music service connected. A service that
    has paused the app is skipped until the pause ends; one account's failure does not stop the others."""
    from . import main  # noqa: F401  (first: in a process of its own, main must load playlists and subscriptions)
    from . import playlists, subscriptions

    con = db.connect()
    lines, failures = [], 0
    try:
        accounts = con.execute("SELECT a.user_id, a.service FROM playlist_accounts a JOIN users u ON u.id=a.user_id"
                               " WHERE a.access_token<>'' ORDER BY a.user_id, a.service").fetchall()
        for n, acc in enumerate(accounts):
            if n:
                time.sleep(PAUSE_BETWEEN)
            c = _users(con, f"SELECT * FROM users WHERE id={int(acc['user_id'])}")[0]
            who = f"{c.user['username']}/{acc['service']}"
            steps = [("playlists", lambda: playlists.pull(c, acc["service"], budget=PLAYLIST_BATCH)),
                     ("subscriptions", lambda: subscriptions.pull(c, acc["service"]))]
            if acc["service"] == "youtube":
                steps.append(("activity", lambda: _stale_activity(c)))
            for label, run in steps:
                try:
                    r = run()
                    if label == "playlists":
                        lines.append(f"{who} playlists: {r['fetched']}/{r['total']} ({r.get('unchanged', 0)} unchanged,"
                                     f" {len(r.get('deferred', []))} for a later run, {len(r['failed'])} failed)")
                    elif label == "subscriptions":
                        lines.append(f"{who} subscriptions: {r['total']} ({r['new']} new, {r['gone']} gone)")
                    else:
                        lines.append(f"{who} activity: {r['checked']}/{r['total']} channels ({len(r['failed'])} failed)")
                except playlists.ServiceError as e:
                    code = playlists.problem_code(c, e)
                    lines.append(f"{who} {label}: {code}")
                    if _is_job_failure(code):
                        failures += 1
                    if e.status == 429:
                        break   # the same app: do not try its subscriptions during the pause either
                except Exception as e:  # noqa: BLE001  (an HTTPException such as not_connected, or a bug)
                    failures += 1
                    lines.append(f"{who} {label}: {getattr(e, 'detail', e)}")
        summary = "; ".join(lines) or "no music service connected"
        record(con, "media-sync", failures == 0, summary)
        youtube_auth_alert(con, summary, saw_youtube=_saw_youtube(lines))
        return {"ok": failures == 0, "summary": summary}
    except Exception:
        record(con, "media-sync", False, traceback.format_exc()[-1500:])
        raise
    finally:
        con.close()


def _stale_activity(c) -> dict:
    """The newest-upload date of the YouTube channels not looked at for a day, the longest-waiting first, at most
    ACTIVITY_BATCH of them: with four runs a day every channel of an account of up to 800 is seen daily."""
    from . import subscriptions

    ids = [r[0] for r in c.con.execute(
        "SELECT id FROM subscriptions WHERE user_id=? AND service='youtube' AND kind='channel' AND state<>'local'"
        " AND (activity_checked IS NULL OR activity_checked<?) ORDER BY activity_checked LIMIT ?",
        (c.uid, db.now() - ACTIVITY_EVERY, ACTIVITY_BATCH)).fetchall()]
    if not ids:
        return {"total": 0, "checked": 0, "failed": []}
    return subscriptions.check_activity(c, "youtube", ids)


def duplicates() -> dict:
    """Every account: the later copies of an address get the tag "duplicate", the oldest never does. http and
    https (and a leading www. and a trailing slash) count as the same address."""
    from .main import mark_duplicates

    con = db.connect()
    try:
        lines = []
        for c in _users(con, "SELECT * FROM users ORDER BY id"):
            r = mark_duplicates(con, c.uid, "duplicate", strict=False)
            lines.append(f"{c.user['username']}: {r['duplicates']} duplicates in {r['groups']} groups"
                         f" (+{r['tagged']} −{r['untagged']})")
        summary = "; ".join(lines)
        record(con, "duplicates", True, summary)
        return {"ok": True, "summary": summary}
    except Exception:
        record(con, "duplicates", False, traceback.format_exc()[-1500:])
        raise
    finally:
        con.close()


def _account_push(c, service: str, budget: int) -> str:
    """One account's daily push. Playlist additions take the budget first. Pending subscription changes use
    what is left, subscribes before unsubscribes. Video removals and playlist deletions run only when no
    addition and no subscription change is still waiting."""
    from . import playlists, subscriptions

    who = f"{c.user['username']}/{service}"
    adds = playlists.push_batch(c, budget, service, stages=("added",))
    left = budget - adds["writes"]
    subs = subscriptions.push_pending(c, service, left)
    sent = len(subs["pushed"]) + len(subs["push_failed"])
    left -= sent
    deletes = {"writes": 0, "completed": [], "deleted": [], "failed": [], "remaining": adds["remaining"]}
    if left and subs["waiting"] == 0:
        deletes = playlists.push_batch(c, left, service, stages=("removed", "delete"))
    line = ""
    if sent or subs["waiting"]:
        line = f"{len(subs['pushed'])} subscription changes sent" + (
            f", {len(subs['push_failed'])} refused" if subs["push_failed"] else "")
        if subs["waiting"]:
            line += f", {subs['waiting']} subscription changes still pending (deletions wait)"
        line += "; "
    writes = adds["writes"] + sent + deletes["writes"]
    unit = "writes" if service == "youtube" else "calls"
    failed = adds["failed"] + deletes["failed"]
    return (f"{who}: {line}{writes} {unit}, {len(adds['completed']) + len(deletes['completed'])} playlists complete, "
            f"{deletes['remaining']} items still pending, {len(deletes['deleted'])} playlists deleted"
            + (f", refused by YouTube: {len(failed)}" if service == "youtube" and failed else ""))


def youtube_push() -> dict:
    """Every account with YouTube connected: up to PUSH_BATCH pending writes (playlists.push_batch). A quota
    that is spent, or a pause YouTube asks for, ends the run without counting as a failure: the next run goes
    on from where this one stopped, since every write is recorded as soon as it is done."""
    from . import main  # noqa: F401
    from . import playlists

    con = db.connect()
    lines, failures = [], 0
    try:
        accounts = con.execute("SELECT user_id FROM playlist_accounts WHERE service='youtube' AND access_token<>''"
                               " ORDER BY user_id").fetchall()
        for n, acc in enumerate(accounts):
            if n:
                time.sleep(PAUSE_BETWEEN)
            c = _users(con, f"SELECT * FROM users WHERE id={int(acc['user_id'])}")[0]
            who = f"{c.user['username']}/youtube"
            try:
                lines.append(_account_push(c, "youtube", PUSH_BATCH))
            except playlists.ServiceError as e:
                code = playlists.problem_code(c, e)
                lines.append(f"{who}: {code}")
                if _is_job_failure(code):
                    failures += 1
            except Exception as e:  # noqa: BLE001
                failures += 1
                lines.append(f"{who}: {getattr(e, 'detail', e)}")
        summary = "; ".join(lines) or "YouTube not connected"
        record(con, "youtube-push", failures == 0, summary)
        youtube_auth_alert(con, summary, saw_youtube=_saw_youtube(lines))
        return {"ok": failures == 0, "summary": summary}
    except Exception:
        record(con, "youtube-push", False, traceback.format_exc()[-1500:])
        raise
    finally:
        con.close()


def spotify_push() -> dict:
    """Every account with Spotify connected: the pending follows and unfollows first (as in youtube_push),
    then pending playlist changes (playlists.push_batch) up to SPOTIFY_BATCH calls in all, one call a second. Spotify has no daily quota but pauses an app that calls too
    much, so the batch stays small and a pause ends the run without counting as a failure."""
    from . import main  # noqa: F401
    from . import playlists

    con = db.connect()
    lines, failures = [], 0
    try:
        accounts = con.execute("SELECT user_id FROM playlist_accounts WHERE service='spotify' AND access_token<>''"
                               " ORDER BY user_id").fetchall()
        playlists.MIN_INTERVAL["spotify"] = max(playlists.MIN_INTERVAL.get("spotify", 0), SPOTIFY_PACE)
        for n, acc in enumerate(accounts):
            if n:
                time.sleep(PAUSE_BETWEEN)
            c = _users(con, f"SELECT * FROM users WHERE id={int(acc['user_id'])}")[0]
            who = f"{c.user['username']}/spotify"
            try:
                lines.append(_account_push(c, "spotify", SPOTIFY_BATCH))
            except playlists.ServiceError as e:
                code = playlists.problem_code(c, e)
                lines.append(f"{who}: {code}")
                if _is_job_failure(code):
                    failures += 1
            except Exception as e:  # noqa: BLE001
                failures += 1
                lines.append(f"{who}: {getattr(e, 'detail', e)}")
        summary = "; ".join(lines) or "Spotify not connected"
        record(con, "spotify-push", failures == 0, summary)
        return {"ok": failures == 0, "summary": summary}
    except Exception:
        record(con, "spotify-push", False, traceback.format_exc()[-1500:])
        raise
    finally:
        con.close()


RUN = {"media-sync": media_sync, "duplicates": duplicates, "youtube-push": youtube_push, "spotify-push": spotify_push}
