#!/usr/bin/env python3
"""
Download the latest video from a TUM-live course, transcribe via NVIDIA NIM.
Designed for n8n workflow integration.

Usage:
    python download_latest.py --config config.yml --course "eist" --transcribe --json
    python download_latest.py --config config.yml --course "fpv" --jumpcut --transcribe --json
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from time import sleep
from typing import Any, cast

import yaml
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webdriver import WebDriver


def parse_args():
    parser = argparse.ArgumentParser(
        description="Download latest TUM-live video and transcribe"
    )
    parser.add_argument(
        "-c", "--config", type=Path, required=True, help="Path to config.yml"
    )
    course_group = parser.add_mutually_exclusive_group(required=True)
    course_group.add_argument("--course", type=str, help="Course name to match")
    course_group.add_argument(
        "--slug",
        type=str,
        help="TUM Live slug (e.g. SoSe26_CS_DWT), looks up course_id from TUM-live config section",
    )
    parser.add_argument("-o", "--output", type=Path, help="Output audio path")
    parser.add_argument("--json", action="store_true", help="Output result as JSON")
    parser.add_argument(
        "--jumpcut", action="store_true", help="Remove silence before transcription"
    )
    parser.add_argument(
        "--transcribe", action="store_true", help="Transcribe with NVIDIA NIM Parakeet"
    )
    parser.add_argument(
        "--language",
        type=str,
        default="multi",
        help="Language code (en-US, de-DE, multi)",
    )
    parser.add_argument(
        "--srt", action="store_true", help="Output transcript as SRT instead of plain text"
    )
    parser.add_argument(
        "--keep-video",
        action="store_true",
        help="Keep the .mp4 file (needed for frame_ocr tool)",
    )
    return parser.parse_args()


def load_config(config_path: Path) -> dict:
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")
    with open(config_path, "r") as f:
        return yaml.load(f, Loader=yaml.SafeLoader)


def find_course(cfg: dict, course_name: str) -> tuple[str, str, str] | None:
    tum_live = cfg.get("TUM-live", {})
    course_map = cfg.get("Course-Map", {})

    # Check if input matches a calendar summary via Course-Map
    mapped = course_map.get(course_name) or course_map.get(course_name.upper())
    if mapped:
        course_name = mapped

    for name, identifier in tum_live.items():
        if course_name.lower() in name.lower():
            parts = identifier.split(":")
            return name, parts[0], parts[1] if len(parts) > 1 else "COMB"
    return None


def login(username: str | None, password: str | None) -> WebDriver:
    driver_options = webdriver.FirefoxOptions()
    if str(os.getenv("HEADLESS", "true")) in ("1", "true", "yes", "on"):
        driver_options.add_argument("--headless")
    if os.getenv("NO-SANDBOX") == "1":
        driver_options.add_argument("--no-sandbox")
    driver = webdriver.Firefox(options=driver_options)
    if username is not None and password is not None:
        driver.get("https://live.rbg.tum.de/login")
        driver.find_element(
            By.XPATH, "/html/body/main/section/article/div/button"
        ).click()
        driver.find_element(By.ID, "username").send_keys(username)
        driver.find_element(By.ID, "password").send_keys(password)
        driver.find_element(By.ID, "username").submit()
        sleep(2)
        if (
            "Couldn't log in. Please double check your credentials."
            in driver.page_source
        ):
            driver.close()
            raise RuntimeError("Username or password incorrect")
    driver.get("https://live.rbg.tum.de/old/")
    return driver


def get_latest_video(
    driver: WebDriver, course_id: str, camera_type: str
) -> tuple[str, str] | None:
    driver.get(f"https://live.rbg.tum.de/old/course/{course_id}")
    links = [l.get_attribute("href") for l in driver.find_elements(By.XPATH, ".//a")]
    video_urls = [
        u
        for u in links
        if u
        and "https://live.rbg.tum.de/w/" in u
        and "/CAM" not in u
        and "/PRES" not in u
        and "/chat" not in u
    ]
    video_urls = list(dict.fromkeys(video_urls))
    if not video_urls:
        return None
    sort_order = driver.find_element(By.ID, "sort_order_button").text
    # TUM Live sort button quirk: when label shows "DESC", the list runs
    # oldest-first (latest is last). When "ASC", newest is first.
    latest_url = video_urls[-1] if "DESC" in sort_order else video_urls[0]
    driver.get(f"{latest_url}/{camera_type}")
    sleep(2)
    filename = driver.find_element(By.XPATH, "//h1").text.strip()
    if (
        "Starts in more than a day" in driver.page_source
        or "Stream is due" in driver.page_source
    ):
        return None
    match = re.search(r"(https://\S+?/playlist\.m3u8.*?)[\'|\"]", driver.page_source)
    return (filename, match.group(1)) if match else None


def _probe_duration(path_or_url: str) -> float:
    """Get duration in seconds via ffprobe."""
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            path_or_url,
        ],
        capture_output=True,
        text=True,
    )
    return float(result.stdout.strip())


def download_audio(
    playlist_url: str, output_path: Path, jumpcut: bool = False, keep_video: bool = False,
    chunk_duration_sec: int = 600,
) -> tuple[Path, list[Path], Path | None]:
    """Download audio from HLS stream, convert to 16kHz mono WAV, and chunk.

    Optimized pipeline:
    - When keep_video is False, downloads only the AAC audio track (skips H.264).
    - Converts and chunks in a single ffmpeg pass (no intermediate full file).

    Returns (full_audio_path, chunk_paths, video_path).
    video_path is None unless keep_video=True.
    """
    import shutil

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path = output_path.with_suffix(".wav")
    video_path = output_path.with_suffix(".mp4")

    # --- Determine audio source ---
    # If we need the video file (keep_video or jumpcut), download full video first.
    # Otherwise, we'll feed the HLS URL directly to ffmpeg with -vn.
    audio_source: str  # either a file path or the playlist URL
    temp_video: Path | None = None

    if keep_video or jumpcut:
        temp_video = video_path if keep_video else output_path.with_suffix(".temp.mp4")
        print("Downloading video...", file=sys.stderr)

        if shutil.which("yt-dlp"):
            subprocess.run(
                [
                    "yt-dlp",
                    "--concurrent-fragments", "4",
                    "-f", "best",
                    "-o", str(temp_video),
                    "--no-playlist", "--progress",
                    playlist_url,
                ],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        if not temp_video.exists():
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hwaccel", "auto",
                    "-i", playlist_url,
                    "-c", "copy", "-f", "mp4",
                    str(temp_video),
                ],
                capture_output=True, check=True,
            )

        if jumpcut:
            print("Removing silence with auto-editor...", file=sys.stderr)
            jc_out = output_path.with_suffix(".jc.wav")
            result = subprocess.run(
                [
                    "auto-editor", str(temp_video),
                    "--edit", "audio",
                    "--silent-speed", "99999",
                    "-c:a", "pcm_s16le", "-ar", "16000", "-vn",
                    "--no_open", "-o", str(jc_out),
                ],
                capture_output=True,
            )
            if not keep_video and temp_video.exists():
                temp_video.unlink()
            if result.returncode != 0:
                raise RuntimeError(f"auto-editor failed: {result.stderr.decode()}")
            audio_source = str(jc_out)
        else:
            audio_source = str(temp_video)
    else:
        # Audio-only: feed HLS URL directly, ffmpeg will skip the video track
        print("Downloading audio only (skipping video track)...", file=sys.stderr)
        audio_source = playlist_url

    # --- Single-pass convert + chunk ---
    duration = _probe_duration(audio_source)
    num_chunks = max(1, int(duration / chunk_duration_sec) + (1 if duration % chunk_duration_sec > 0 else 0))
    actual_chunk_dur = duration / num_chunks

    chunks: list[Path] = []
    if num_chunks == 1:
        # Single chunk — write directly to output_path
        subprocess.run(
            [
                "ffmpeg", "-y",
                "-i", audio_source,
                "-vn", "-acodec", "pcm_s16le",
                "-ar", "16000", "-ac", "1",
                str(output_path),
            ],
            capture_output=True, check=True,
        )
        chunks.append(output_path)
        print(
            f"Audio: {output_path.name} ({output_path.stat().st_size / 1024 / 1024:.1f} MB)",
            file=sys.stderr,
        )
    else:
        for i in range(num_chunks):
            start = i * actual_chunk_dur
            chunk_path = output_path.with_stem(f"{output_path.stem}_chunk{i:03d}")
            subprocess.run(
                [
                    "ffmpeg", "-y",
                    "-ss", str(start),
                    "-i", audio_source,
                    "-t", str(actual_chunk_dur),
                    "-vn", "-acodec", "pcm_s16le",
                    "-ar", "16000", "-ac", "1",
                    str(chunk_path),
                ],
                capture_output=True, check=True,
            )
            chunks.append(chunk_path)
            print(
                f"Chunk {i + 1}/{num_chunks}: {chunk_path.name} "
                f"({chunk_path.stat().st_size / 1024 / 1024:.1f} MB)",
                file=sys.stderr,
            )

    # Clean up intermediate files
    jc_out = output_path.with_suffix(".jc.wav")
    if jc_out.exists() and jc_out not in chunks:
        jc_out.unlink()
    if temp_video and not keep_video and temp_video.exists():
        temp_video.unlink()

    returned_video = video_path if keep_video and video_path.exists() else None
    return output_path, chunks, returned_video


def transcribe_nim(audio_path: Path, api_key: str, language: str = "multi") -> dict:
    """Transcribe a single WAV chunk via NVIDIA NIM gRPC."""
    import riva.client

    auth = riva.client.Auth(
        use_ssl=True,
        uri="grpc.nvcf.nvidia.com:443",
        metadata_args=[
            ["function-id", "71203149-d3b7-4460-8231-1be2543a1fca"],
            ["authorization", f"Bearer {api_key}"],
        ],
    )
    asr_service = riva.client.ASRService(auth)

    with open(audio_path, "rb") as f:
        audio = f.read()

    print(
        f"Transcribing {audio_path.name} ({len(audio) / 1024 / 1024:.1f} MB)...",
        file=sys.stderr,
    )
    config = riva.client.RecognitionConfig(
        language_code=language,
        max_alternatives=1,
        enable_automatic_punctuation=True,
        enable_word_time_offsets=True,
        encoding=riva.client.AudioEncoding.LINEAR_PCM,
        sample_rate_hertz=16000,
        audio_channel_count=1,
    )

    response = cast(Any, asr_service.offline_recognize(audio, config))

    segments = []
    words = []
    full_text = []
    for result in response.results:
        alt = result.alternatives[0]
        full_text.append(alt.transcript)
        for w in alt.words:
            words.append(
                {
                    "word": w.word,
                    "start": w.start_time,
                    "end": w.end_time,
                }
            )
        if alt.words:
            segments.append(
                {
                    "start": alt.words[0].start_time,
                    "end": alt.words[-1].end_time,
                    "text": alt.transcript,
                }
            )

    return {"text": "\n".join(full_text), "segments": segments, "words": words}


def transcribe_chunked(
    chunks: list[Path], api_key: str, language: str = "multi",
) -> dict:
    """Transcribe pre-chunked audio files in parallel."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    results_by_index: dict[int, dict] = {}
    with ThreadPoolExecutor(max_workers=min(len(chunks), 10)) as pool:
        futures = {
            pool.submit(transcribe_nim, chunk, api_key, language): i
            for i, chunk in enumerate(chunks)
        }
        for future in as_completed(futures):
            idx = futures[future]
            results_by_index[idx] = future.result()

    # Get chunk durations for time offsets, clean up temp chunks
    chunk_durations: list[float] = []
    for chunk in chunks:
        chunk_durations.append(_probe_duration(str(chunk)))

    # Merge in order with correct time offsets
    all_text = []
    all_segments = []
    all_words = []
    time_offset = 0.0

    for i in range(len(chunks)):
        result = results_by_index[i]
        all_text.append(result["text"])

        for seg in result["segments"]:
            seg["start"] += time_offset
            seg["end"] += time_offset
            all_segments.append(seg)

        for w in result["words"]:
            w["start"] += time_offset
            w["end"] += time_offset
            all_words.append(w)

        time_offset += chunk_durations[i]

    return {"text": "\n".join(all_text), "segments": all_segments, "words": all_words}


def format_srt_time(seconds: float) -> str:
    """Convert seconds to SRT timestamp format HH:MM:SS,mmm."""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int((seconds % 1) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def segments_to_srt(segments: list[dict]) -> str:
    """Convert transcription segments to SRT format."""
    lines = []
    for i, seg in enumerate(segments, 1):
        start = format_srt_time(seg["start"])
        end = format_srt_time(seg["end"])
        lines.append(f"{i}")
        lines.append(f"{start} --> {end}")
        lines.append(seg["text"].strip())
        lines.append("")
    return "\n".join(lines)


def sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]|[\x00-\x20]', "_", name)


def main():
    from dotenv import load_dotenv

    load_dotenv()

    args = parse_args()

    try:
        cfg = load_config(args.config)

        if args.slug:
            # Derive course_id from slug + current academic term
            from datetime import datetime, timezone
            from cron_digest import derive_term

            year, term = derive_term(datetime.now(timezone.utc))
            course_id = f"{year}/{term}/{args.slug}"
            camera_type = "COMB"

            # Try to get a friendly name from config, fall back to slug
            course_name = args.slug
            for name, identifier in cfg.get("TUM-live", {}).items():
                parts = identifier.split("/")
                if len(parts) >= 3:
                    slug = parts[2].split(":", 1)[0]
                    if slug == args.slug:
                        course_name = name
                        camera_type = (
                            identifier.split(":", 1)[1]
                            if ":" in identifier
                            else "COMB"
                        )
                        break
        else:
            course_info = find_course(cfg, args.course)
            if not course_info:
                result = {
                    "success": False,
                    "error": f"Course '{args.course}' not found in config",
                }
                print(json.dumps(result))
                sys.exit(1)

            course_name, course_id, camera_type = course_info
        username, password = cfg.get("Username"), cfg.get("Password")

        driver = login(username, password)
        try:
            video_info = get_latest_video(driver, course_id, camera_type)
        finally:
            driver.close()

        if not video_info:
            result = {
                "success": False,
                "error": f"No videos found for course '{course_name}'",
            }
            print(json.dumps(result))
            sys.exit(1)

        video_name, playlist_url = video_info

        if args.output:
            output_path = args.output
        else:
            output_folder = Path(cfg.get("Output-Folder", tempfile.gettempdir()))
            output_path = (
                output_folder / course_name / f"{sanitize_filename(video_name)}.wav"
            )

        keep_video = args.keep_video or args.srt
        actual_path, chunks, video_path = download_audio(
            playlist_url, output_path, jumpcut=args.jumpcut, keep_video=keep_video
        )

        # Skip if already transcribed
        ext = ".srt" if args.srt else ".txt"
        transcript_path = actual_path.with_suffix(ext)
        if transcript_path.exists() and args.transcribe:
            with open(transcript_path, "r", encoding="utf-8") as f:
                existing = f.read()
            result = {
                "success": True,
                "course": course_name,
                "video_name": video_name,
                "audio_path": str(actual_path.absolute()),
                "transcript": existing,
                "transcript_path": str(transcript_path.absolute()),
                "cached": True,
            }
            if video_path:
                result["video_path"] = str(video_path.absolute())
            print(json.dumps(result, ensure_ascii=False))
            sys.exit(0)

        result = {
            "success": True,
            "course": course_name,
            "video_name": video_name,
            "audio_path": str(actual_path.absolute()),
        }
        if video_path:
            result["video_path"] = str(video_path.absolute())

        if args.transcribe:
            api_key = os.getenv("NVIDIA_NIM_API_KEY")
            if not api_key:
                result = {"success": False, "error": "Set NVIDIA_NIM_API_KEY in .env"}
                print(json.dumps(result))
                sys.exit(1)

            transcript = transcribe_chunked(chunks, api_key, args.language)

            if args.srt:
                srt_content = segments_to_srt(transcript["segments"])
                transcript_path = actual_path.with_suffix(".srt")
                with open(transcript_path, "w", encoding="utf-8") as f:
                    f.write(srt_content)
                result["transcript"] = srt_content
            else:
                transcript_path = actual_path.with_suffix(".txt")
                with open(transcript_path, "w", encoding="utf-8") as f:
                    f.write(transcript["text"])
                result["transcript"] = transcript["text"]

            result["transcript_path"] = str(transcript_path.absolute())

        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            print(result.get("transcript_path") or result["audio_path"])

    except Exception as e:
        result = {"success": False, "error": str(e)}
        print(json.dumps(result))
        sys.exit(1)


if __name__ == "__main__":
    main()
