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


def bench_rows(log):
    return [dict(item.split("=", 1) for item in line.split())
            for line in log.read_text(encoding="utf-8").splitlines() if line.startswith("pair=")]


def validate_playback(row):
    for phase in ("idle", "scan"):
        if (any(int(row[phase + key]) <= 0 for key in ("Ms", "Position", "Rendered", "Ui"))
                or any(int(row[phase + key]) < 0 for key in ("Dropped", "Missed", "Missing", "Buffer", "Gaps"))
                or int(row[phase + "Missed"]) > int(row[phase + "Ui"])):
            raise ValueError(f"No measurable playback: pair {row['pair']} {phase}")


def print_playback(arm, label):
    for phase in ("idle", "scan"):
        totals = {key: sum(int(row[phase + key]) for row in arm)
                  for key in ("Ms", "Position", "Rendered", "Dropped", "Ui",
                              "Missed", "Missing", "Buffer", "Gaps")}
        drop = 100 * totals["Dropped"] / (totals["Dropped"] + totals["Rendered"])
        jank = 100 * totals["Missed"] / totals["Ui"]
        print(f"PLAYBACK {label} phase={phase} "
              + " ".join(f"{key}={value}" for key, value in totals.items())
              + f" dropped_pct={drop:.3f} missed_ui_pct={jank:.3f}")


def compare_workers(log, hd):
    rows = bench_rows(log)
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
            validate_playback(row)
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
            print_playback(arm, f"workers={workers}")


def compare_routes(log, pairs):
    rows = bench_rows(log)
    wanted = [(pair, route) for pair in range(1, pairs + 1)
              for route in (("local", "platform") if pair % 2 else ("platform", "local"))]
    if ([(int(row["pair"]), row["route"]) for row in rows] != wanted
            or len({int(row["pid"]) for row in rows}) != len(wanted)):
        raise ValueError("Missing alternating decoder arms or repeated app process")
    for row in rows:
        label = f"pair={row['pair']} route={row['route']}"
        if row["timeout"] != "false" or not 0 < int(row["analysisMs"]) <= 45_000:
            raise ValueError(f"45-second reference limit failed: {label}")
        if (row["failure"] != "-" or row["fallbacks"] != "0" or row["windows"] != "3"
                or row["separate"] != "true" or row["retained"] != "576"
                or not re.fullmatch(r"[0-9a-f]{64}", row["evidence"])):
            raise ValueError(f"Incomplete reference evidence: {label}")
        validate_playback(row)
    arms = {route: [row for row in rows if row["route"] == route] for route in ("local", "platform")}
    codecs = {route: {row["codec"] for row in arm} for route, arm in arms.items()}
    if (codecs["local"] != {"c2.android.avc.decoder"} or len(codecs["platform"]) != 1
            or not re.fullmatch(r"c2\.[\w.]+\.decoder", next(iter(codecs["platform"])))
            or codecs["local"] == codecs["platform"]):
        raise ValueError(f"Could not compare two distinct, fixed decoder implementations: {codecs}")
    if len({row["evidence"] for row in rows}) != 1:
        raise ValueError("Decoder routes changed reference timestamps, edges or luma; no equivalent-input speed result")
    print(f"REFERENCE_FRAME_PARITY=PASS pairs={pairs} retained=576")
    if pairs == 1:
        return
    for first, second in zip(rows[::2], rows[1::2], strict=True):
        times = {row["route"]: row["analysisMs"] for row in (first, second)}
        print(f"route_pair={first['pair']} local_ms={times['local']} platform_ms={times['platform']}")
    medians = {}
    for route, arm in arms.items():
        times = [int(row["analysisMs"]) for row in arm]
        medians[route] = median(times)
        print(f"route={route} codec={arm[0]['codec']} reference_median_ms={medians[route]} slowest_ms={max(times)}")
        print_playback(arm, f"route={route}")
    reduction = 100 * (1 - medians["platform"] / medians["local"])
    print(f"REFERENCE_ONLY_MEDIAN_REDUCTION_PCT={reduction:.2f}; not the whole Quick scan")


def generate_playback(out, profile):
    width, height, seconds = profile
    playback = out / "playback.mp4"
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-n", "-f", "lavfi", "-i",
        f"testsrc2=size={width}x{height}:rate={FPS}:duration={seconds}", "-an",
        "-c:v", "libx264", "-threads", "1", "-preset", "ultrafast", "-profile:v", "baseline",
        "-crf", "16", "-g", "48", "-movflags", "+faststart", str(playback),
    ], check=True, timeout=180)
    check_video(playback, FPS * seconds, profile)
    print("playback.mp4: verified independent 1080p motion fixture")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New fixture directory or existing benchmark log")
    parser.add_argument("--workers", action="store_true", help="Generate three extra related videos for worker testing")
    parser.add_argument("--compare-workers", action="store_true", help="Compare the ten records in a benchmark log")
    parser.add_argument("--compare-routes", type=int, choices=[1, 5], help="Qualify one decoder pair or compare five")
    parser.add_argument("--hd", action="store_true", help="Use the 1080p active-playback profile")
    parser.add_argument("--reference-only", action="store_true", help="Only generate the 1080p reference and motion video")
    args = parser.parse_args()
    if args.compare_workers:
        compare_workers(args.directory, args.hd)
        return
    if args.compare_routes:
        compare_routes(args.directory, args.compare_routes)
        return
    if args.reference_only and not args.hd:
        parser.error("--reference-only requires --hd")
    out = args.directory
    out.mkdir()

    profile = HD if args.hd else SMALL
    _, _, seconds = profile
    source_frames = FPS * seconds
    source = pictures(seed=1907, count=source_frames)
    encode(out / "reference.mp4", source, profile)
    decoded = decode_checked(out / "reference.mp4", source_frames, profile)
    if args.reference_only:
        generate_playback(out, profile)
        print("reference.mp4: verified 72 s 1080p reference, no companion fixture needed")
        return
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
        generate_playback(out, profile)


if __name__ == "__main__":
    main()
