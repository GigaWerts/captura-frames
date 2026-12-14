# captura-frames

GTK application that extracts one random frame per time window (5 seconds by
default) from video files. The extracted JPEG images are saved in a `captures`
folder next to each video.

## Features

- Drag and drop videos onto the window, or use the video chooser.
- One random frame per time window, extracted with frame-accurate seeking.
- Frames are extracted in parallel by NVIDIA CUDA (NVDEC) workers and CPU
  workers sharing the same task queue, with automatic CPU fallback when CUDA is
  unavailable or fails on a file.
- Configurable interval, JPEG quality and GPU usage through
  `~/.config/captura-frames/config.json`.
- Window size is remembered between sessions.
- Previous captures for the same video are replaced on each run.

## Requirements

- Python 3 with PyGObject (GTK 3)
- FFmpeg and FFprobe
- An NVIDIA GPU with CUDA enabled in FFmpeg for hardware acceleration
  (optional; CPU-only mode works without it)

## Usage

Graphical interface:

```bash
python3 capture_frames_drop.py [videos...]
```

Command line:

```bash
./extract_random_frames.sh "video.mp4" ["another.mkv" ...]
python3 capture_frames.py --interval 5 --quality 2 "video.mp4"
python3 capture_frames.py --no-gpu "video.mp4"
```

The launcher `captura-frames` in `~/.local/bin` opens the GTK window.

## Configuration

`~/.config/captura-frames/config.json`:

```json
{
  "intervalo": 5,
  "qualidade": 2,
  "usar_gpu": true,
  "largura": 680,
  "altura": 700
}
```

## Credits

- FFmpeg (video decoding and JPEG encoding) — <https://ffmpeg.org/>
- GTK / PyGObject (graphical interface) — <https://pygobject.gnome.org/>
- NVIDIA CUDA / NVDEC (hardware video decoding)

## Usage notice

Personal, non-commercial project. Not intended for sale, resale or commercial
distribution, and not affiliated with or endorsed by the owners of the
mentioned trademarks or tools.

## AI usage

Part of this project was created, reviewed or documented with the help of AI
tools, including **OpenCode**.
