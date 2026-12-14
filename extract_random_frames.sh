#!/usr/bin/env bash
# CLI wrapper for drag-and-drop usage.
# Usage: ./extract_random_frames.sh "video.mp4" ["another.mkv" ...]

set -e
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$DIR/capture_frames.py" "$@"
