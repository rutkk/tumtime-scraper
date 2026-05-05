#!/usr/bin/env python3
"""
n8n workflow integration script.
Parses calendar event JSON and downloads the matching course's latest video as MP3.

Usage:
    echo '[{"summary": "Ü zu DS", ...}]' | python n8n_download.py --config config.yml
    python n8n_download.py --config config.yml --event '{"summary": "Ü zu DS"}'
    python n8n_download.py --config config.yml --summary "Ü zu DS"
"""

import argparse
import json
import re
import sys
from pathlib import Path

import yaml

# Import from download_latest
from download_latest import (
    load_config,
    login,
    get_latest_video,
    download_as_mp3,
    sanitize_filename
)


def parse_args():
    parser = argparse.ArgumentParser(description="n8n integration for TUM-live video download")
    parser.add_argument("-c", "--config", type=Path, required=True, help="Path to config.yml")
    parser.add_argument("--event", type=str, help="Calendar event JSON (single event or array)")
    parser.add_argument("--summary", type=str, help="Event summary/title to match directly")
    parser.add_argument("-o", "--output", type=Path, help="Output MP3 path")
    return parser.parse_args()


def extract_summary(event_data) -> str | None:
    """Extract summary from event data (handles both single event and array)."""
    if isinstance(event_data, list):
        if len(event_data) > 0:
            return event_data[0].get("summary")
    elif isinstance(event_data, dict):
        return event_data.get("summary")
    return None


def match_course_from_summary(cfg: dict, summary: str) -> tuple[str, str, str] | None:
    """
    Match a course from the event summary.
    Tries various matching strategies:
    1. Direct course name match
    2. Abbreviation match (e.g., "DS" -> "Diskrete Strukturen")
    3. Partial match
    """
    tum_live = cfg.get("TUM-live", {})
    summary_lower = summary.lower()
    
    # Common abbreviation mappings (extend as needed)
    abbreviations = {
        "ds": ["diskrete strukturen", "ds"],
        "gra": ["graphenalgorithmen", "gra"],
        "gad": ["grundlagen algorithmen", "gaud", "gad"],
        "fpv": ["funktionale programmierung", "fpv"],
        "eist": ["einführung in die softwaretechnik", "eist"],
        "linalg": ["lineare algebra", "linalg", "mla"],
        "ana": ["analysis", "ana"],
        "theo": ["theoretische informatik", "theo"],
    }
    
    # Extract potential course identifier from summary
    # Common patterns: "Ü zu DS", "VL DS", "DS Übung", etc.
    words = re.findall(r'\b\w+\b', summary_lower)
    
    for course_key, identifier in tum_live.items():
        course_key_lower = course_key.lower()
        
        # Direct match with course key
        if course_key_lower in summary_lower:
            parts = identifier.split(":")
            return course_key, parts[0], parts[1] if len(parts) > 1 else "COMB"
        
        # Check if any word matches the course key
        for word in words:
            if word == course_key_lower:
                parts = identifier.split(":")
                return course_key, parts[0], parts[1] if len(parts) > 1 else "COMB"
            
            # Check abbreviation mappings
            if word in abbreviations:
                for variant in abbreviations[word]:
                    if variant == course_key_lower or variant in course_key_lower:
                        parts = identifier.split(":")
                        return course_key, parts[0], parts[1] if len(parts) > 1 else "COMB"
    
    return None


def main():
    args = parse_args()
    
    try:
        # Load config
        cfg = load_config(args.config)
        
        # Get summary from various sources
        summary = None
        
        if args.summary:
            summary = args.summary
        elif args.event:
            event_data = json.loads(args.event)
            summary = extract_summary(event_data)
        else:
            # Try reading from stdin
            stdin_data = sys.stdin.read().strip()
            if stdin_data:
                try:
                    event_data = json.loads(stdin_data)
                    summary = extract_summary(event_data)
                except json.JSONDecodeError:
                    # Treat as plain text summary
                    summary = stdin_data
        
        if not summary:
            result = {"success": False, "error": "No event summary provided"}
            print(json.dumps(result))
            sys.exit(1)
        
        # Match course from summary
        course_info = match_course_from_summary(cfg, summary)
        if not course_info:
            result = {
                "success": False, 
                "error": f"Could not match course from summary: '{summary}'",
                "available_courses": list(cfg.get("TUM-live", {}).keys())
            }
            print(json.dumps(result))
            sys.exit(1)
        
        course_name, course_id, camera_type = course_info
        
        # Get credentials
        username = cfg.get("Username")
        password = cfg.get("Password")
        
        # Login and get latest video
        driver = login(username, password)
        try:
            video_info = get_latest_video(driver, course_id, camera_type)
        finally:
            driver.close()
        
        if not video_info:
            result = {"success": False, "error": f"No videos found for course '{course_name}'"}
            print(json.dumps(result))
            sys.exit(1)
        
        video_name, playlist_url = video_info
        
        # Determine output path
        if args.output:
            output_path = args.output
        else:
            import tempfile
            output_folder = Path(cfg.get("Output-Folder", tempfile.gettempdir()))
            safe_name = sanitize_filename(video_name)
            output_path = output_folder / course_name / f"{safe_name}.mp3"
        
        # Download as MP3
        if not download_as_mp3(playlist_url, output_path):
            result = {"success": False, "error": "Failed to download/convert video"}
            print(json.dumps(result))
            sys.exit(1)
        
        # Success - output JSON for n8n
        result = {
            "success": True,
            "matched_summary": summary,
            "course": course_name,
            "video_name": video_name,
            "mp3_path": str(output_path.absolute())
        }
        print(json.dumps(result))
        
    except Exception as e:
        result = {"success": False, "error": str(e)}
        print(json.dumps(result))
        sys.exit(1)


if __name__ == "__main__":
    main()
