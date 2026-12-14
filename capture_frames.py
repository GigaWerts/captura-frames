#!/usr/bin/env python3
"""Extract one random frame per time window from video files.

Each frame is grabbed with an accurate seek. Extraction tasks are shared
between NVIDIA CUDA (NVDEC) workers and CPU workers, so both the GPU and
the CPU accelerate the result simultaneously.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

CONFIG_PATH = Path.home() / ".config" / "captura-frames" / "config.json"
DEFAULT_INTERVAL = 5.0
DEFAULT_QUALITY = 2
DEFAULT_GPU_WORKERS = 3
DEFAULT_CPU_WORKERS_CAP = 4


def load_config() -> dict:
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(data: dict) -> None:
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)
    except OSError:
        pass


def cuda_available() -> bool:
    try:
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-hwaccels"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "cuda" in out.split()


def probe_duration(video: Path) -> float:
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=nw=1:nk=1",
            str(video),
        ],
        text=True,
        timeout=60,
    ).strip()
    duration = float(out)
    if duration <= 0:
        raise ValueError("invalid duration")
    return duration


def plan_targets(duration: float, interval: float, rng: random.Random) -> list[float]:
    """Pick a uniform random instant inside each interval window."""
    targets = []
    start = 0.0
    # Leave a small margin at the end so the requested frame always exists.
    safe_duration = max(0.0, duration - 0.05)
    while start < duration:
        end = min(start + interval, duration)
        if end - start > 0.001:
            upper = min(end, safe_duration)
            if upper <= start:
                upper = min(end, start + max(0.001, (end - start) / 2))
            targets.append(rng.uniform(start, max(start, upper)))
        start += interval
    return targets


def build_command(
    video: Path, target: float, quality: int, use_gpu: bool, output: Path
) -> list[str]:
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error"]
    if use_gpu:
        cmd += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
    cmd += [
        "-ss",
        f"{target:.3f}",
        "-i",
        str(video),
        "-map",
        "0:V:0?",
        "-frames:v",
        "1",
    ]
    if use_gpu:
        cmd += ["-vf", "hwdownload,format=nv12"]
    cmd += ["-q:v", str(quality), "-update", "1", str(output)]
    return cmd


def extract_one(
    video: Path,
    target: float,
    quality: int,
    use_gpu: bool,
    output: Path,
) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            build_command(video, target, quality, use_gpu, output),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return False, str(exc)
    if result.returncode != 0 or not output.is_file():
        err = result.stderr.strip().splitlines()
        message = err[-1] if err else f"ffmpeg exited with code {result.returncode}"
        return False, message
    return True, ""


def remove_old_frames(outdir: Path, stem: str, log) -> None:
    pattern = re.compile(re.escape(stem) + r"_frame_\d+\.jpg$")
    removed = 0
    try:
        entries = list(outdir.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.is_file() and pattern.match(entry.name):
            try:
                entry.unlink()
                removed += 1
            except OSError:
                pass
    if removed:
        log(f"Removendo {removed} captura(s) antiga(s) de \"{outdir}\".")


def capture_video(
    video: Path,
    *,
    interval: float,
    quality: int,
    use_gpu: bool,
    cpu_workers: int,
    gpu_workers: int,
    log,
    progress,
) -> bool:
    if not video.is_file():
        log(f"[ERRO] Arquivo não encontrado: \"{video}\"")
        return False

    try:
        duration = probe_duration(video)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log(f"[ERRO] Não foi possível ler a duração de \"{video}\": {exc}")
        return False

    outdir = video.resolve().parent / "captures"
    try:
        outdir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log(f"[ERRO] Não foi possível criar \"{outdir}\": {exc}")
        return False

    stem = video.stem
    remove_old_frames(outdir, stem, log)

    rng = random.Random()
    targets = plan_targets(duration, interval, rng)
    total = len(targets)

    mode = "GPU (CUDA) + CPU" if use_gpu else "CPU"
    log("")
    log("--------------------------------------------------------------------")
    log(f" Vídeo : {video}")
    log(f" Saída : {outdir}/{stem}_frame_####.jpg")
    log(f" Passo : 1 frame sorteado a cada {interval:g} segundo(s)")
    log(f" Modo  : {mode}")
    log("--------------------------------------------------------------------")

    if total == 0:
        log("[ERRO] Vídeo curto demais para capturar frames.")
        return False

    tasks: queue.Queue = queue.Queue()
    for idx, target in enumerate(targets, start=1):
        tasks.put((idx, target))

    lock = threading.Lock()
    state = {"done": 0, "gpu": 0, "cpu": 0, "failed": 0, "gpu_warned": False}
    proc_id = os.getpid()

    def on_result(ok: bool, backend: str, idx: int, target: float, error: str) -> None:
        with lock:
            state["done"] += 1
            if ok:
                state[backend] += 1
            else:
                state["failed"] += 1
                log(f"[ERRO] Frame {idx} ({target:.2f}s): {error}")
            done = state["done"]
        if progress is not None:
            progress(done, total, f"{video.name}: {done}/{total}")

    def worker(backend: str) -> None:
        while True:
            try:
                idx, target = tasks.get_nowait()
            except queue.Empty:
                return
            temp = outdir / f".capture_tmp_{proc_id}_{threading.get_ident()}_{idx:04d}.jpg"
            final = outdir / f"{stem}_frame_{idx:04d}.jpg"

            ok = False
            error = ""
            used = backend
            if backend == "gpu":
                ok, error = extract_one(video, target, quality, True, temp)
                if not ok:
                    with lock:
                        warn = not state["gpu_warned"]
                        state["gpu_warned"] = True
                    if warn:
                        log("[AVISO] Falha na GPU; continuando pela CPU.")
                    try:
                        temp.unlink()
                    except OSError:
                        pass
            if not ok:
                used = "cpu"
                ok, error = extract_one(video, target, quality, False, temp)

            if ok:
                try:
                    os.replace(temp, final)
                except OSError as exc:
                    ok = False
                    error = str(exc)
            if not ok:
                try:
                    temp.unlink()
                except OSError:
                    pass
            on_result(ok, used, idx, target, error)

    threads = [
        threading.Thread(target=worker, args=("gpu",), daemon=True)
        for _ in range(gpu_workers)
    ]
    threads += [
        threading.Thread(target=worker, args=("cpu",), daemon=True)
        for _ in range(cpu_workers)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    log(
        f"Aceleração: GPU {state['gpu']} frame(s), CPU {state['cpu']} frame(s)"
        + (f", {state['failed']} falha(s)." if state["failed"] else ".")
    )
    saved = state["gpu"] + state["cpu"]
    if saved:
        log(f"OK -> {saved} frame(s) salvos em \"{outdir}\"")
    return state["failed"] == 0


def capture_videos(
    videos,
    *,
    interval: float = DEFAULT_INTERVAL,
    quality: int = DEFAULT_QUALITY,
    use_gpu: bool = True,
    cpu_workers: int | None = None,
    gpu_workers: int | None = None,
    log=None,
    progress=None,
) -> int:
    log = log or (lambda message: print(message, flush=True))

    if not videos:
        return 0
    if shutil.which("ffmpeg") is None:
        log("[ERRO] ffmpeg não encontrado no PATH.")
        log("       Instale com: sudo apt install ffmpeg")
        return 1
    if shutil.which("ffprobe") is None:
        log("[ERRO] ffprobe não encontrado no PATH.")
        return 1
    if interval <= 0:
        log("[ERRO] O intervalo deve ser maior que zero.")
        return 1
    if not 2 <= int(quality) <= 31:
        log("[ERRO] A qualidade JPEG deve estar entre 2 e 31.")
        return 1

    gpu = bool(use_gpu) and cuda_available()
    if use_gpu and not gpu:
        log("[AVISO] CUDA não disponível no ffmpeg; usando somente CPU.")

    cpu_count = os.cpu_count() or 2
    if not cpu_workers:
        cpu_workers = max(1, min(DEFAULT_CPU_WORKERS_CAP, cpu_count // 3))
    cpu_workers = max(1, int(cpu_workers))
    gpu_workers = max(1, int(gpu_workers or DEFAULT_GPU_WORKERS)) if gpu else 0

    failed = False
    for item in videos:
        video = Path(item).expanduser()
        ok = capture_video(
            video,
            interval=float(interval),
            quality=int(quality),
            use_gpu=gpu,
            cpu_workers=cpu_workers,
            gpu_workers=gpu_workers,
            log=log,
            progress=progress,
        )
        if not ok:
            failed = True

    log("")
    if failed:
        log("Finalizado com erros.")
        return 1
    log("Concluído!")
    return 0


def main(argv=None) -> int:
    config = load_config()
    parser = argparse.ArgumentParser(
        description=(
            "Extrai um frame aleatório a cada N segundos de cada vídeo. "
            "As imagens vão para a pasta 'captures' ao lado de cada vídeo."
        )
    )
    parser.add_argument("videos", nargs="*", help="Arquivos de vídeo")
    parser.add_argument(
        "--interval",
        type=float,
        default=float(config.get("intervalo", DEFAULT_INTERVAL)),
        help="Janela em segundos entre frames sorteados (padrão: %(default)s)",
    )
    parser.add_argument(
        "--quality",
        type=int,
        default=int(config.get("qualidade", DEFAULT_QUALITY)),
        help="Qualidade JPEG, 2 (melhor) a 31 (pior) (padrão: %(default)s)",
    )
    parser.add_argument(
        "--no-gpu",
        "--cpu",
        dest="use_gpu",
        action="store_false",
        default=bool(config.get("usar_gpu", True)),
        help="Desativa a aceleração por GPU (CUDA)",
    )
    parser.add_argument("--cpu-workers", type=int, default=None, help="Workers de CPU")
    parser.add_argument("--gpu-workers", type=int, default=None, help="Workers de GPU")
    args = parser.parse_args(argv)

    if not args.videos:
        parser.print_help()
        return 0

    return capture_videos(
        args.videos,
        interval=args.interval,
        quality=args.quality,
        use_gpu=args.use_gpu,
        cpu_workers=args.cpu_workers,
        gpu_workers=args.gpu_workers,
    )


if __name__ == "__main__":
    sys.exit(main())
