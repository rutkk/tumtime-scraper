"""
cron_digest.py — TUM Live new recording detector.
Polls TUM Live public courses API and outputs JSON array to stdout for n8n.
"""

import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


def derive_term(now: datetime) -> tuple[int, str]:
    """Req 3.2: Derive academic year and term from current date.
    Jan-Mar → (year-1, 'W'), Apr-Sep → (year, 'S'), Oct-Dec → (year, 'W')
    """
    month = now.month
    year = now.year
    if month <= 3:
        return (year - 1, "W")
    if month <= 9:
        return (year, "S")
    return (year, "W")


def build_slug_to_key(config: dict) -> dict[str, str]:
    """Req 7.1: Build reverse lookup slug → course_key from TUM-live config section.
    Config format: course_key → "year/term/slug:camera"
    e.g. 'FPV' → '2026/S/SoSe26_CS_FuProuVer:COMB' → slug 'SoSe26_CS_FuProuVer' → 'FPV'
    """
    result = {}
    for course_key, identifier in config.get("TUM-live", {}).items():
        parts = identifier.split("/")
        if len(parts) < 3:
            continue
        slug = parts[2].split(":", 1)[0]
        result[slug] = course_key
    return result


def find_new_recordings(
    courses: list[dict],
    state: dict,
    max_age_hours: int,
    now: datetime | None = None,
    processing_delay_hours: float = 1.0,
) -> list[dict]:
    """Req 4.1-4.4: Filter courses to those with unprocessed, recent recordings.

    A recording is considered ready when End + processing_delay_hours < now,
    giving TUM Live time to finish encoding the VOD.

    Returns list of dicts: {stream_id, slug, course_name, hls_url, recording_end}
    """
    if now is None:
        now = datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    cutoff = now - timedelta(hours=max_age_hours)
    delay = timedelta(hours=processing_delay_hours)
    results = []

    for course in courses:
        last_recording = course.get("LastRecording")
        if not last_recording:
            continue

        end_str = last_recording.get("End", "")
        hls_url = last_recording.get("HLSUrl", "")
        stream_id = last_recording.get("ID")

        if end_str == "0001-01-01T00:00:00Z" or not end_str:
            continue
        if not hls_url:
            continue
        if str(stream_id) in state:
            continue

        try:
            end_dt = datetime.fromisoformat(end_str.replace("Z", "+00:00"))
        except ValueError:
            logger.warning("Could not parse recording end time: %s", end_str)
            continue

        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
        if end_dt < cutoff:
            continue
        # Not ready yet — still within the processing window
        if end_dt + delay > now:
            logger.debug("Skipping %s — still within processing window (ended %s)", course.get("Slug", ""), end_str)
            continue

        results.append(
            {
                "stream_id": stream_id,
                "slug": course.get("Slug", ""),
                "course_name": course.get("Name", ""),
                "hls_url": hls_url,
                "recording_end": end_str,
            }
        )

    return results


def load_state(path: Path) -> dict:
    """Req 6.3: Load state store from disk. Returns empty dict if file missing."""
    try:
        with path.open("r", encoding="utf-8") as file:
            return json.load(file)
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("Failed to read state store %s: %s", path, exc)
        raise


def save_state(path: Path, state: dict) -> None:
    """Req 6.4: Atomically write state store to disk (temp file + os.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8") as file:
            json.dump(state, file, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except OSError as exc:
        logger.error("Failed to write state store %s: %s", path, exc)
        raise


def fetch_public_courses(jwt: str, year: int, term: str) -> list[dict]:
    """Req 3.1: GET /api/courses/public with JWT cookie. Returns parsed JSON array."""
    import requests

    url = f"https://live.rbg.tum.de/api/courses/public?year={year}&term={term}"
    resp = requests.get(url, cookies={"jwt": jwt}, timeout=30)
    resp.raise_for_status()
    return resp.json()


def check_has_active_users(course_key: str, redis_url: str, redis_token: str) -> bool:
    """Req 5: Check if course has ≥1 subscriber via Upstash REST SCARD.
    Returns True on error (fail-open to avoid missing digests).
    """
    import requests

    try:
        url = f"{redis_url}/scard/course:{course_key}"
        resp = requests.get(
            url, headers={"Authorization": f"Bearer {redis_token}"}, timeout=5
        )
        resp.raise_for_status()
        count = resp.json().get("result", 0)
        return int(count) > 0
    except Exception:
        logger.warning(
            "Subscriber check failed for %s — proceeding (fail-open)", course_key
        )
        return True


def main() -> None:
    """Main entry point: poll TUM Live, detect new recordings, output JSON to stdout."""
    import argparse
    import fcntl
    import re

    import requests
    from dotenv import load_dotenv

    load_dotenv()

    parser = argparse.ArgumentParser(description="TUM Live new recording detector")
    parser.add_argument("--config", required=True, type=Path, help="Path to config.yml")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Log what would be output without marking state",
    )
    parser.add_argument(
        "--max-age-hours",
        type=int,
        default=48,
        help="Skip recordings older than N hours (default: 48)",
    )
    parser.add_argument(
        "--all-courses",
        action="store_true",
        help="Include courses not in config (use sanitized slug as key)",
    )
    parser.add_argument("--verbose", action="store_true", help="Set log level to DEBUG")
    parser.add_argument(
        "--state-file",
        type=Path,
        default=Path("./output/processed_streams.json"),
        help="Path to state store JSON",
    )
    args = parser.parse_args()

    # Logging setup — all to stderr, stdout reserved for JSON output
    log_level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        format="%(asctime)s %(levelname)s %(message)s",
        level=log_level,
        stream=sys.stderr,
    )

    # Load config
    try:
        import yaml

        with open(args.config, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
    except FileNotFoundError:
        logger.error("Config file not found: %s", args.config)
        sys.exit(1)
    except Exception as exc:
        logger.error("Failed to load config: %s", exc)
        sys.exit(1)

    # Load state store
    try:
        state = load_state(args.state_file)
    except Exception as exc:
        logger.error("Failed to load state store: %s", exc)
        sys.exit(1)

    # File lock to prevent overlapping runs
    lock_path = args.state_file.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = open(lock_path, "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        logger.warning("Another instance is running (lock held). Exiting.")
        sys.exit(0)

    try:
        # Read env vars
        redis_url = os.environ.get("UPSTASH_REDIS_URL", "")
        redis_token = os.environ.get("UPSTASH_REDIS_TOKEN", "")

        # Authenticate with TUM Live
        logger.info("Starting poll cycle")
        username = cfg.get("Username")
        password = cfg.get("Password")

        from download_latest import login

        driver = login(username, password)
        try:
            jwt = next(
                (c["value"] for c in driver.get_cookies() if c["name"] == "jwt"),
                None,
            )
        finally:
            driver.quit()

        if not jwt:
            logger.error("JWT cookie not found after login")
            sys.exit(1)

        # Derive academic term and fetch courses
        now = datetime.now(timezone.utc)
        year, term = derive_term(now)
        logger.info("Fetching public courses for %s/%s", year, term)

        try:
            courses = fetch_public_courses(jwt, year, term)
        except Exception as exc:
            logger.error("Failed to fetch public courses: %s", exc)
            sys.exit(1)

        logger.info("Fetched %d courses", len(courses))

        # Filter new recordings
        new_recordings = find_new_recordings(courses, state, args.max_age_hours, now)
        logger.info("Found %d new recordings", len(new_recordings))

        if not new_recordings:
            logger.info("No new recordings found")
            print("[]")
            sys.exit(0)

        # Build output list
        # Batch-fetch short names from Redis (course_shorts hash: slug → FPV, DWT, etc.)
        short_names = {}
        if redis_url and redis_token:
            try:
                slugs_to_check = [rec["slug"] for rec in new_recordings]
                for s in slugs_to_check:
                    resp = requests.get(
                        f"{redis_url}/hget/course_shorts/{s}",
                        headers={"Authorization": f"Bearer {redis_token}"},
                        timeout=5,
                    )
                    resp.raise_for_status()
                    val = resp.json().get("result")
                    if val:
                        short_names[s] = val
            except Exception:
                logger.warning("Failed to fetch course short names from Redis")

        output = []
        for rec in new_recordings:
            slug = rec["slug"]

            # Check subscribers — Redis keys are lowercase slugs (course:sose26_diwahr)
            has_active_users = True
            if redis_url and redis_token:
                has_active_users = check_has_active_users(
                    slug.lower(), redis_url, redis_token
                )

            # course_key: short name (FPV) if available, else slug
            course_key = short_names.get(slug, slug)

            # Parse date for output
            try:
                end_dt = datetime.fromisoformat(
                    rec["recording_end"].replace("Z", "+00:00")
                )
                date_str = end_dt.strftime("%Y-%m-%d")
            except ValueError:
                date_str = rec["recording_end"][:10]

            output.append(
                {
                    "slug": slug,
                    "short_name": course_key,
                    "full_name": rec["course_name"],
                    "date": date_str,
                    "stream_id": rec["stream_id"],
                    "hls_url": rec["hls_url"],
                    "hasActiveUsers": has_active_users,
                }
            )

        # Output JSON to stdout
        print(json.dumps(output, ensure_ascii=False))

        # Mark as processed (unless dry-run)
        if not args.dry_run:
            for rec in new_recordings:
                slug = rec["slug"]
                state[str(rec["stream_id"])] = {
                    "course_name": rec["course_name"],
                    "slug": slug,
                    "processed_at": now.isoformat(),
                    "recording_end": rec["recording_end"],
                }
            try:
                save_state(args.state_file, state)
            except Exception as exc:
                logger.error("Failed to save state store: %s", exc)
                sys.exit(1)
        else:
            logger.info("Dry run — state not updated")

        logger.info("Poll cycle complete")

    finally:
        fcntl.flock(lock_file, fcntl.LOCK_UN)
        lock_file.close()


if __name__ == "__main__":
    main()
