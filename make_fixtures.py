"""Make only generated H.264 pictures; this tool never reads local media."""
import argparse
import json
from pathlib import Path
import random
import re
from statistics import median
import subprocess


FPS = 24
SMALL = (320, 192, 36)
HD = (1920, 1080, 72)
SIDE = 16
GRID = SIDE * SIDE
DELAYED = {"shift-500ms.mp4": FPS // 2, "shift-27s.mp4": FPS * 27}
WORKER_DELAYS = {"shift-250ms.mp4": FPS // 4, "shift-1000ms.mp4": FPS, "shift-1500ms.mp4": FPS * 3 // 2}


def pictures(seed, count):
    rng = random.Random(seed)
    scenes = (bytes(rng.randrange(40, 216) for _ in range(GRID))
              for _ in range((count + 3) // 4))
    return b"".join(scene * 4 for scene in scenes)[:count * GRID]


def encode(path, raw, profile):
    if len(raw) % GRID:
        raise ValueError("Pictures must be complete")
    width, height, _ = profile
    preset = ["-preset", "ultrafast"] if profile == HD else []
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-n",
        "-f", "rawvideo", "-pixel_format", "gray", "-video_size", "16x16",
        "-framerate", str(FPS), "-i", "pipe:0", "-an",
        "-filter_threads", "1", "-vf", f"scale={width}:{height}:flags=neighbor,format=yuv420p",
        "-c:v", "libx264", "-threads", "1", *preset, "-profile:v", "baseline", "-crf", "16",
        "-g", "48", "-keyint_min", "48", "-sc_threshold", "0", "-movflags", "+faststart",
        str(path),
    ], input=raw, check=True, timeout=180)


def check_video(path, count, profile):
    width, height, _ = profile
    info = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
        "-show_entries", "stream=codec_name,width,height,avg_frame_rate,nb_read_packets",
        "-of", "json", str(path),
    ], timeout=20))
    stream, = info["streams"]
    expected = {"codec_name": "h264", "width": width, "height": height,
                "avg_frame_rate": "24/1", "nb_read_packets": str(count)}
    if stream != expected:
        raise ValueError(f"{path.name}: wrong codec, size, rate or packet count: {stream}")


def decode_checked(path, count, profile):
    check_video(path, count, profile)
    raw = subprocess.check_output([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-threads", "1",
        "-i", str(path), "-map", "0:v:0", "-an", "-filter_threads", "1",
        "-vf", "extractplanes=y,scale=16:16:flags=neighbor",
        "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1",
    ], timeout=180)
    if len(raw) != count * GRID:
        raise ValueError(f"{path.name}: decoded picture count did not agree")
    return raw


def mean_pixel_difference(a, b):
    if not a or len(a) != len(b):
        raise ValueError("Mismatch in decoded picture spans")
    return sum(abs(x - y) for x, y in zip(a, b, strict=True)) / len(a)


def compare_workers(log, hd):
    rows = [dict(item.split("=", 1) for item in line.split())
            for line in log.read_text(encoding="utf-8").splitlines() if line.startswith("pair=")]
    expected_order = [(pair, workers) for pair in range(1, 6)
                      for workers in ((1, 2) if pair % 2 else (2, 1))]
    order = [(int(row["pair"]), int(row["workers"])) for row in rows]
    if order != expected_order or len({int(row["pid"]) for row in rows}) != 10:
        raise ValueError("Expected five alternating pairs and ten different app processes")
    for row in rows:
        frames = [int(value) for value in row["retained"].split(",")]
        hashes = row["hashes"].split(",")
        if (row["load"] != ("hd-playback" if hd else "idle")
                or not 0 < int(row["analysisMs"]) <= 45_000
                or row["peak"] != row["workers"] or len(frames) != 6 or min(frames) <= 0
                or len(hashes) != 6 or any(not re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes)):
            raise ValueError(f"Missing concurrency or frame evidence: pair {row['pair']}")
        if hd:
            for phase in ("idle", "scan"):
                if (any(int(row[phase + key]) <= 0 for key in ("Ms", "Position", "Rendered", "Ui"))
                        or any(int(row[phase + key]) < 0 for key in ("Dropped", "Missed", "Missing", "Buffer", "Gaps"))
                        or int(row[phase + "Missed"]) > int(row[phase + "Ui"])):
                    raise ValueError(f"No measurable playback: pair {row['pair']} workers {row['workers']} {phase}")
    reference_evidence = {key: rows[0][key] for key in ("retained", "offsetsUs", "hashes")}
    for serial, parallel in zip(rows[::2], rows[1::2], strict=True):
        if any(row[key] != value for row in (serial, parallel) for key, value in reference_evidence.items()):
            raise ValueError(f"Frame evidence or offsets changed in pair {serial['pair']}")
        arms = {int(row["workers"]): row for row in (serial, parallel)}
        print(f"pair={serial['pair']} serial_ms={arms[1]['analysisMs']} two_workers_ms={arms[2]['analysisMs']}")
    timings = [[int(row["analysisMs"]) for row in rows if int(row["workers"]) == workers]
               for workers in (1, 2)]
    for workers, times in enumerate(timings, 1):
        print(f"workers={workers} analysis_median_ms={median(times)} analysis_slowest_ms={max(times)}")
    improvement = 100 * (1 - median(timings[1]) / median(timings[0]))
    print(f"SYNTHETIC_FRAME_PARITY=PASS retained={rows[0]['retained']} offsets_us={rows[0]['offsetsUs']}")
    print(f"SYNTHETIC_MEDIAN_REDUCTION_PCT={improvement:.2f} "
          f"verdict={'MEETS_SYNTHETIC_TARGET' if improvement >= 20 else 'BELOW_SYNTHETIC_TARGET'}")
    if hd:
        for workers in (1, 2):
            arm = [row for row in rows if int(row["workers"]) == workers]
            for phase in ("idle", "scan"):
                totals = {key: sum(int(row[phase + key]) for row in arm)
                          for key in ("Ms", "Position", "Rendered", "Dropped", "Ui",
                                      "Missed", "Missing", "Buffer", "Gaps")}
                drop = 100 * totals["Dropped"] / (totals["Dropped"] + totals["Rendered"])
                jank = 100 * totals["Missed"] / totals["Ui"]
                print(f"PLAYBACK workers={workers} phase={phase} "
                      + " ".join(f"{key}={value}" for key, value in totals.items())
                      + f" dropped_pct={drop:.3f} missed_ui_pct={jank:.3f}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New fixture directory or existing benchmark log")
    parser.add_argument("--workers", action="store_true", help="Generate three extra related videos for worker testing")
    parser.add_argument("--compare-workers", action="store_true", help="Compare the ten records in a benchmark log")
    parser.add_argument("--hd", action="store_true", help="Use the 1080p active-playback profile")
    args = parser.parse_args()
    if args.compare_workers:
        compare_workers(args.directory, args.hd)
        return
    out = args.directory
    out.mkdir()

    profile = HD if args.hd else SMALL
    width, height, seconds = profile
    source_frames = FPS * seconds
    source = pictures(seed=1907, count=source_frames)
    encode(out / "reference.mp4", source, profile)
    decoded = decode_checked(out / "reference.mp4", source_frames, profile)
    delays = DELAYED | WORKER_DELAYS if args.workers or args.hd else DELAYED
    if args.hd:
        delays = {name: shift for name, shift in delays.items() if name != "shift-27s.mp4"}
    for i, (name, delay) in enumerate(delays.items()):
        encode(out / name, pictures(seed=6043 + i, count=delay) + source, profile)
        copied = decode_checked(out / name, source_frames + delay, profile)
        correct = mean_pixel_difference(decoded, copied[delay * GRID:])
        wrong = mean_pixel_difference(decoded[:-4 * GRID], copied[(delay + 4) * GRID:])
        if correct > 6 or wrong < 30:
            raise ValueError(f"{name}: fixture check failed (correct={correct:.2f}, wrong={wrong:.2f})")
        print(f"{name}: {delay / FPS:.3f}s shift, correct/wrong pixel difference={correct:.2f}/{wrong:.2f}")

    encode(out / "unrelated.mp4", pictures(seed=4419, count=source_frames), profile)
    unrelated = decode_checked(out / "unrelated.mp4", source_frames, profile)
    difference = mean_pixel_difference(decoded, unrelated)
    if difference < 30:
        raise ValueError("The negative control is not unrelated")
    print(f"unrelated.mp4: same-time pixel difference={difference:.2f}; {len(delays) + 2} generated clips verified")
    if args.hd:
        playback = out / "playback.mp4"
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-n", "-f", "lavfi", "-i",
            f"testsrc2=size={width}x{height}:rate={FPS}:duration={seconds}", "-an",
            "-c:v", "libx264", "-threads", "1", "-preset", "ultrafast", "-profile:v", "baseline",
            "-crf", "16", "-g", "48", "-movflags", "+faststart", str(playback),
        ], check=True, timeout=180)
        check_video(playback, source_frames, profile)
        print("playback.mp4: verified independent 1080p motion fixture")


if __name__ == "__main__":
    main()
