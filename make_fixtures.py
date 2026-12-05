"""Make only generated H.264 pictures; this tool never reads local media."""
import argparse
from bisect import bisect_right
import csv
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import random
import re
import signal
import shlex
from statistics import median
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
import zipfile


FPS = 24
SMALL = (320, 192, 36)
HD = (1920, 1080, 72)
SIDE = 16
GRID = SIDE * SIDE
DELAYED = {"shift-500ms.mp4": FPS // 2, "shift-27s.mp4": FPS * 27}
WORKER_DELAYS = {"shift-250ms.mp4": FPS // 4, "shift-1000ms.mp4": FPS, "shift-1500ms.mp4": FPS * 3 // 2}
EDIT_SHIFTS = (FPS // 2, -3 * FPS // 4, 5 * FPS // 4)


def pictures(seed, count):
    rng = random.Random(seed)
    scenes = (bytes(rng.randrange(40, 216) for _ in range(GRID))
              for _ in range((count + 3) // 4))
    return b"".join(scene * 4 for scene in scenes)[:count * GRID]


def encode(path, raw, profile, fps=FPS, reordered=False):
    if len(raw) % GRID:
        raise ValueError("Pictures must be complete")
    width, height, _ = profile
    preset = ["-preset", "ultrafast"] if profile == HD else []
    codec_profile = ["-profile:v", "main", "-bf", "2"] if reordered else ["-profile:v", "baseline"]
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-n",
        "-f", "rawvideo", "-pixel_format", "gray", "-video_size", "16x16",
        "-framerate", str(fps), "-i", "pipe:0", "-an",
        "-filter_threads", "1", "-vf", f"scale={width}:{height}:flags=neighbor,format=yuv420p",
        "-c:v", "libx264", "-threads", "1", *preset, *codec_profile, "-crf", "16",
        "-g", "48", "-keyint_min", "48", "-sc_threshold", "0", "-movflags", "+faststart",
        str(path),
    ], input=raw, check=True, timeout=180)


def check_video(path, count, profile, fps=FPS):
    width, height, _ = profile
    info = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
        "-show_entries", "stream=codec_name,width,height,avg_frame_rate,nb_read_packets",
        "-of", "json", str(path),
    ], timeout=20))
    stream, = info["streams"]
    expected = {"codec_name": "h264", "width": width, "height": height,
                "avg_frame_rate": f"{fps}/1", "nb_read_packets": str(count)}
    if stream != expected:
        raise ValueError(f"{path.name}: wrong codec, size, rate or packet count: {stream}")


def decode_checked(path, count, profile, fps=FPS):
    check_video(path, count, profile, fps)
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


# Public synthetic scene clock, independent of frame rate. Only MP4 pixels and PTS reach Kotlin.
CADENCE_HZ = 6000
CADENCE_WINDOWS = ((8, 16), (32, 40), (56, 64))
# id, frames per second, picture delay in clock ticks, scene seed, luma adjustment
CADENCE_CASES = ((0, 24, 0, 7129, 0), (1, 24, 0, 7129, 3), (2, 30, 0, 7129, 0),
                 (3, 30, 120, 7129, 0), (4, 30, -120, 7129, 0), (5, 30, 0, 9241, 0))
CADENCE_LIMITS_US = ((-2000, 2000), (-2000, 2000), (12000, 28000), (-28000, -12000), None)
HOLDOUT_CASES = ((0, 30, 0, 42347, 0), (1, 30, 0, 42347, -3), (2, 24, 0, 42347, 0),
                 (3, 24, 144, 42347, 0), (4, 24, -108, 42347, 0), (5, 24, 0, 72419, 0))
HOLDOUT_LIMITS_US = ((-2000, 2000), (-2000, 2000), (16000, 32000), (-26000, -10000), None)


def cadence_scenes(seed):
    timing, image = random.Random(seed), random.Random(seed + 555)
    cuts = [0]
    while (tick := cuts[-1] + timing.randrange(900, 1950)) < (HD[2] - 1) * CADENCE_HZ:
        cuts.append(tick)
    return cuts, [bytes(image.randrange(40, 216) for _ in range(GRID)) for _ in cuts]


def qualify_cadence_track(raw, stamps, cuts, scenes, step, delay):
    # Recover transitions from decoded pixels, not from the clock used to generate the inputs.
    if len(stamps) * GRID != len(raw) or list(stamps) != list(range(0, HD[2] * CADENCE_HZ, step)):
        raise ValueError("Missing decoded pictures or noncanonical presentation timestamps")
    detected = []
    previous = raw[:GRID]
    for index in range(1, len(stamps)):
        current = raw[index * GRID:(index + 1) * GRID]
        if mean_pixel_difference(current, previous) > 20:
            detected.append(index)
        previous = current
    if len(detected) != len(cuts) - 1:
        raise ValueError("Decoded scene sequence has missing or extra cuts")
    brackets = []
    for index, cut, scene in zip([0, *detected], cuts, scenes, strict=True):
        if mean_pixel_difference(raw[index * GRID:(index + 1) * GRID], scene) > 12:
            raise ValueError("Decoded scene has the wrong identity")
        if index:
            lo, hi = stamps[index - 1] - cut, stamps[index] - cut
            if not lo < delay <= hi:
                raise ValueError("Decoded presentation brackets contradict the injected delay")
            brackets.append((cut, lo, hi))
    bounds = []
    for start, stop in CADENCE_WINDOWS:
        region = [(lo, hi) for cut, lo, hi in brackets if start * CADENCE_HZ <= cut < stop * CADENCE_HZ]
        if len(region) < 16:
            raise ValueError("Too few independently observed cuts in a Quick region")
        bounds.append((max(lo for lo, _ in region), min(hi for _, hi in region)))
    return bounds


def generate_cadence_fixtures(directory, holdout=False):
    reference_bounds = None
    family = "holdout" if holdout else "cadence"
    for clip, fps, delay, seed, tint in (HOLDOUT_CASES if holdout else CADENCE_CASES):
        cuts, scenes = cadence_scenes(seed)
        step = CADENCE_HZ // fps
        pixels = [bytes(x + tint for x in scene) for scene in scenes]
        count = HD[2] * fps
        raw = b"".join(pixels[max(0, bisect_right(cuts, index * step - delay) - 1)] for index in range(count))
        path = directory / f"{family}-{clip}.mp4"
        encode(path, raw, HD, fps=fps)
        decoded = decode_checked(path, count, HD, fps=fps)
        pts = json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-threads", "1", "-select_streams", "v:0", "-show_frames",
            "-show_entries", "stream=time_base:frame=best_effort_timestamp", "-of", "json", str(path),
        ], timeout=180))
        time_unit = Fraction(pts["streams"][0]["time_base"]) * CADENCE_HZ
        stamps = [int(frame["best_effort_timestamp"]) * time_unit for frame in pts["frames"]]
        if any(stamp.denominator != 1 for stamp in stamps):
            raise ValueError("Timestamp must be exact on the fixture clock")
        bounds = qualify_cadence_track(decoded, [int(stamp) for stamp in stamps], cuts, scenes, step, delay)
        if clip == 0:
            reference_bounds = bounds
        if clip == 5:
            print(f"CADENCE_MEDIA family={family} id={clip} fps={fps} frames={count} unrelated=true cuts={len(cuts)-1}")
            continue
        relative = [(lo - rhi, hi - rlo) for (lo, hi), (rlo, rhi) in zip(bounds, reference_bounds, strict=True)]
        if not all(delay - 60 <= lo <= delay <= hi <= delay + 60 for lo, hi in relative):
            raise ValueError(f"Decoded scenes cannot distinguish the three timing classes: {relative}")
        print(f"CADENCE_MEDIA family={family} id={clip} fps={fps} frames={count} cuts={len(cuts)-1} "
              f"truthTicks={delay} intervalTicks={relative} ticksPerSecond={CADENCE_HZ}")


def generate_edit_mix(directory, holdout=False):
    # Truth stays on the fixture side. Production receives only MP4 pictures and timestamps.
    for family, size in (((3, 6),) if holdout else enumerate((6, 2, 2))):
        for clip in range(size):
            fps = (30 if clip == 0 else 24) if holdout else (24 if clip == 0 else 30)
            step = CADENCE_HZ // fps
            unrelated = family == 0 and clip == 5
            rng = random.Random((93983, 37489, 17041, 61303)[family] + (50000 if unrelated else 0))
            if family == 1:
                cuts = [0, 1200, 2700, 4200]  # Repeat every second, not just in one scoring window.
            else:
                cuts = [0]
                spacing = (4020, 5120) if holdout else (2550, 3510)
                while (tick := cuts[-1] + rng.randrange(*spacing)) < HD[2] * CADENCE_HZ:
                    cuts.append(tick)
            scenes = [bytes(rng.randrange(40, 216) for _ in range(GRID)) for _ in cuts]
            if family == 0:
                for i in range(6, len(scenes), 6):
                    scenes[i] = scenes[2]  # A recurring image in an otherwise nonperiodic edit.
            fades = [1440 if i and (family == 2 or family == 0 and i % 3 == 0) else 0 for i in range(len(cuts))]
            shifts = ((0, 0, 0), (120, 120, 120), (-120, -120, -120), (120, 2700, -1800),
                      (24000, 24000, 24000), (0, 0, 0))[clip]
            if holdout:
                shifts = ((0, 0, 0), (0, 0, 0), (144, 144, 144), (-108, -108, -108),
                          (120, 120, 120), (144, 900, -780))[clip]
                span = 2880 if clip == 4 else 1920
                fades = [0] + [span] * (len(cuts) - 1)
                cuts = [0] + [t - (span-1920)//2 for t in cuts[1:]]
            overlay = family == 0 and clip in (1, 2)
            frames = []
            for pts in range(0, HD[2] * CADENCE_HZ, step):
                tick = pts - shifts[min(2, pts // (24 * CADENCE_HZ))]
                if family == 1:
                    tick %= CADENCE_HZ
                i = max(0, bisect_right(cuts, tick) - 1)
                elapsed = tick - cuts[i]
                image = scenes[i]
                if fades[i] and 0 <= elapsed < fades[i]:
                    w, total = ((elapsed**2 * (3*fades[i] - 2*elapsed), fades[i]**3)
                                if holdout else (elapsed, fades[i]))
                    image = bytes((a * (total - w) + b * w + total // 2) // total
                                  for a, b in zip(scenes[i-1], image, strict=True))
                if overlay:
                    image = bytearray(image)
                    for y in (14, 15):
                        for x in range(4, 12):
                            p = y * SIDE + x
                            ink = 212 if (x + y + pts // 1500) % 3 else 46
                            image[p] = (image[p] + ink) // 2
                frames.append(bytes(image))
            path = directory / f"editmix-{family}-{clip}.mp4"
            encode(path, b"".join(frames), HD, fps=fps)
            raw = decode_checked(path, len(frames), HD, fps=fps)
            meta = json.loads(subprocess.check_output([
                "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_packets",
                "-show_entries", "stream=time_base:packet=pts", "-of", "json", str(path),
            ], timeout=180))
            unit = Fraction(meta["streams"][0]["time_base"]) * CADENCE_HZ
            stamps = [int(p["pts"]) * unit for p in meta["packets"]]
            if stamps != list(range(0, HD[2] * CADENCE_HZ, step)):
                raise ValueError("Encoded edit lost its presentation cadence")
            decoded = [raw[p:p + GRID] for p in range(0, len(raw), GRID)]
            if max(mean_pixel_difference(a, b) for a, b in zip(decoded, frames, strict=True)) > 12:
                raise ValueError("Encoded pictures differ from the intended edits")
            if clip == 0:
                primary, primary_cuts, primary_fades = decoded, cuts, fades
                primary_step = step
                primary_widths = []
            if family == 1:
                repeat_error = max(mean_pixel_difference(a, b) for a, b in zip(decoded[:-fps], decoded[fps:], strict=True))
                motion = median(mean_pixel_difference(a, b) for a, b in zip(decoded, decoded[fps // 2:]))
                if repeat_error > 4 or motion < 25:
                    raise ValueError("Periodic evidence must actually repeat on screen and must not be a still")
                if clip:
                    for start, stop in CADENCE_WINDOWS:
                        for sec in range(start, stop):
                            for phase in (600, 1800, 3350, 5000):
                                tick = sec * CADENCE_HZ + phase
                                a = primary[round(tick / (CADENCE_HZ // 24))]
                                for alias in (-CADENCE_HZ, 0, CADENCE_HZ):
                                    b = decoded[round((tick + shifts[0] + alias) / step)]
                                    if mean_pixel_difference(a, b) > 5:
                                        raise ValueError("Decoded pair does not really match at all three aliases")
                print(f"EDIT_MEDIA group={family} id={clip} repeatError={repeat_error:.3f} motion={motion:.3f}")
                continue
            # Recover midpoint times from decoded pixels projected between their two actual
            # plateau frames. Ignore the caption strip. This is independent of the app scorer.
            recovered = []
            for region, (start, stop) in enumerate(CADENCE_WINDOWS):
                if clip:
                    distances = []
                    for j in range(len(primary_cuts)-1):
                        plateau = (primary_cuts[j] + primary_fades[j] + primary_cuts[j+1]) // 2
                        if start * CADENCE_HZ <= plateau < stop * CADENCE_HZ:
                            a = primary[round(plateau / primary_step)][:13*SIDE]
                            b = decoded[round((plateau + shifts[region]) / step)][:13*SIDE]
                            distances.append(mean_pixel_difference(a, b))
                    if len(distances) < 8 or (median(distances) < 25 if unrelated else max(distances) > 6):
                        raise ValueError("Cross-file scene identities contradict this edit")
                offsets, widths = [], []
                for cut, duration in zip(cuts, fades, strict=True):
                    if not duration or not start * CADENCE_HZ <= cut < stop * CADENCE_HZ:
                        continue
                    begin = cut + shifts[region]
                    first = (begin - 1) // step
                    last = (begin + duration + step - 1) // step
                    old, new = decoded[first][:13*SIDE], decoded[last][:13*SIDE]
                    delta = [b-a for a, b in zip(old, new, strict=True)]
                    norm = sum(d*d for d in delta)
                    if norm < 100 * len(delta):
                        raise ValueError("Dissolve endpoints are indistinguishable")
                    level = [sum((b-a)*d for a, b, d in zip(old, decoded[j][:13*SIDE], delta, strict=True)) / norm
                             for j in range(first, last+1)]
                    crossings = []
                    for target in ((.25, .5, .75) if holdout else (.5,)):
                        edges = [j for j in range(1, len(level)) if level[j-1] < target <= level[j]]
                        if len(edges) != 1:
                            raise ValueError("No unique crossing in the independently decoded transition")
                        j, = edges
                        fraction = (target-level[j-1]) / (level[j]-level[j-1])
                        crossings.append((first + j - 1 + fraction) * step)
                    offsets.append(median(crossings) - cut - duration / 2)
                    widths.append((crossings[-1]-crossings[0]) / 6)
                if (len(offsets) < 3 or abs(median(offsets) - shifts[region]) > 30 or
                        max(abs(v-shifts[region]) for v in offsets) > 60):
                    raise ValueError("Decoded transitions do not independently establish this region's timing")
                recovered.append(f"{median(offsets) / 6:.3f}")
                if holdout:
                    width = median(widths)
                    if clip == 0:
                        primary_widths.append(width)
                    elif clip == 4:
                        if width < primary_widths[region] + 28:
                            raise ValueError("Midpoint impostor must have measurably different slopes")
                    elif abs(width - primary_widths[region]) > 6:
                        raise ValueError("A valid held-out transition changed its decoded shape")
            print(f"EDIT_MEDIA group={family} id={clip} recoveredMs={','.join(recovered)} overlay={overlay}")


def bench_rows(log):
    return [dict(item.split("=", 1) for item in line.split())
            for line in log.read_text(encoding="utf-8").splitlines() if line.startswith("pair=")]


def validate_playback(row):
    for phase in ("idle", "scan"):
        if (any(int(row[phase + key]) <= 0 for key in ("Ms", "Position", "Rendered", "Ui"))
                or any(int(row[phase + key]) < 0 for key in ("Dropped", "Missed", "Missing", "Buffer", "Gaps"))
                or int(row[phase + "Missed"]) > int(row[phase + "Ui"])):
            raise ValueError(f"No measurable playback: {row.get('pair', row.get('mode', '?'))} {phase}")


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


def compare_routes(log, pairs, case="reference"):
    all_rows = bench_rows(log)
    rows = [row for row in all_rows if row.get("case", "reference") == case]
    retained = 576 if case == "reference" else 864
    wanted = [(pair, route) for pair in range(1, pairs + 1)
              for route in (("local", "platform") if pair % 2 else ("platform", "local"))]
    if ([(int(row["pair"]), row["route"]) for row in rows] != wanted
            or len({int(row["pid"]) for row in all_rows}) != len(all_rows)):
        raise ValueError("Missing alternating decoder arms or repeated app process")
    for row in rows:
        label = f"case={case} pair={row['pair']} route={row['route']}"
        if row["timeout"] != "false" or not 0 < int(row["analysisMs"]) <= 45_000:
            raise ValueError(f"45-second measured stage limit failed: {label}")
        if (row["failure"] != "-" or row["fallbacks"] != "0" or row["windows"] != "3"
                or row["separate"] != "true" or int(row["retained"]) != retained
                or not re.fullmatch(r"[0-9a-f]{64}", row["evidence"])):
            raise ValueError(f"Incomplete picture evidence: {label}")
        if case != "reference":
            if (not 0 <= int(row["referenceMs"]) <= 45_000
                    or not 0 <= int(row["scoreMs"]) <= int(row["analysisMs"])
                    or not re.fullmatch(r"[0-9a-f]{64}", row["referenceEvidence"])):
                raise ValueError(f"Missing or incomplete prepared reference: {label}")
            if case == "conflicting" and row["offsetUs"] != "null":
                raise ValueError(f"Incompatible edits must never receive an offset: {label}")
            if case == "matched" and not abs(float(row["offsetUs"]) - 500_000.0) <= 2_000.0:
                raise ValueError(f"Known +500 ms match moved or was rejected: {label}")
        validate_playback(row)
    arms = {route: [row for row in rows if row["route"] == route] for route in ("local", "platform")}
    codecs = {route: {row["codec"] for row in arm} for route, arm in arms.items()}
    if (codecs["local"] != {"c2.android.avc.decoder"} or len(codecs["platform"]) != 1
            or not re.fullmatch(r"c2\.[\w.]+\.decoder", next(iter(codecs["platform"])))
            or codecs["local"] == codecs["platform"]):
        raise ValueError(f"Could not compare two distinct, fixed decoder implementations: {codecs}")
    if len({row["evidence"] for row in rows}) != 1:
        raise ValueError("Decoder routes changed timestamps, edges or luma; no equivalent-input speed result")
    stage = "REFERENCE" if case == "reference" else "COMPANION"
    if case != "reference":
        seeds = [dict(item.split("=", 1) for item in line.split()[1:])
                 for line in log.read_text(encoding="utf-8").splitlines() if line.startswith("seed pid=")]
        reference_hashes = {row["referenceEvidence"] for row in all_rows}
        if (len(seeds) != 1 or int(seeds[0]["pid"]) in {int(row["pid"]) for row in all_rows}
                or not 0 < int(seeds[0]["referenceMs"]) <= 45_000 or seeds[0]["frames"] != "576"
                or reference_hashes != {seeds[0]["evidence"]}):
            raise ValueError("Missing or changed reference seed or shared reference process")
        if len({row["offsetUs"] for row in rows}) != 1:
            raise ValueError("Proposed offset changed between decoder routes")
        print(f"COMPANION_OFFSET_CHECK=PASS case={case} offset_us={rows[0]['offsetUs']}")
    print(f"{stage}_FRAME_PARITY=PASS case={case} pairs={pairs} retained={retained}")
    if pairs == 1:
        return
    for first, second in zip(rows[::2], rows[1::2], strict=True):
        times = {row["route"]: row["analysisMs"] for row in (first, second)}
        print(f"route_pair={first['pair']} case={case} local_ms={times['local']} platform_ms={times['platform']}")
    medians = {}
    for route, arm in arms.items():
        times = [int(row["analysisMs"]) for row in arm]
        medians[route] = median(times)
        print(f"route={route} case={case} codec={arm[0]['codec']} {stage.lower()}_median_ms={medians[route]} slowest_ms={max(times)}")
        print_playback(arm, f"route={route}")
    reduction = 100 * (1 - medians["platform"] / medians["local"])
    print(f"{stage}_ONLY_MEDIAN_REDUCTION_PCT={reduction:.2f}; not the whole Quick scan")


def compare_wider_playback(log, pairs):
    rows = bench_rows(log)
    order = [(pair, arm) for pair in range(1, pairs + 1)
             for arm in (("continuous", "reuse") if pair % 2 else ("reuse", "continuous"))]
    if ([(int(row["pair"]), row["arm"]) for row in rows] != order
            or len({int(row["pid"]) for row in rows}) != len(rows)):
        raise ValueError("Missing alternating Wider trial or repeated process")
    full, reuse = ([row for row in rows if row["arm"] == arm] for arm in ("continuous", "reuse"))
    for row in rows:
        if (row["rawCounts"] != "1728,1740" or row["selected"] != "1728,1740"
                or not 0 < int(row["seedMs"]) <= 45_000 or not 0 < int(row["analysisMs"]) < 180_000
                or not abs(float(row["offsetUs"]) - 500_000.0) <= 2_000.0
                or row["seedCodec"] != "c2.android.avc.decoder"
                or row["codec"] != "c2.goldfish.h264.decoder"
                or any(not re.fullmatch(r"[0-9a-f]{64},[0-9a-f]{64}", row[key])
                       for key in ("seed", "raw", "scored"))):
            raise ValueError("Changed codec, timing, offset, or incomplete Wider evidence")
        validate_playback(row)
    if any(len({row[key] for row in rows}) != 1 for key in ("seed", "raw", "scored", "offsetUs")):
        raise ValueError("Wider paths did not consume identical evidence")
    for direct, cached in zip(full, reuse, strict=True):
        if direct["packets"] != "1728,1740":
            raise ValueError("Continuous Wider read did not cover both files")
        gap_counts = tuple(int(value) for value in cached["packets"].split(","))
        if len(gap_counts) != 2 or not all(0 < n < reference for n, reference in zip(gap_counts, (1728, 1740))):
            raise ValueError("Retry did not actually decode fewer packets for both files")
        print(f"WIDER_PLAYBACK_PAIR={direct['pair']} continuous_ms={direct['analysisMs']} "
              f"reuse_ms={cached['analysisMs']} full_packets={direct['packets']} gap_packets={cached['packets']}")
    print(f"WIDER_PLAYBACK_PARITY=PASS pairs={pairs} offset_us={rows[0]['offsetUs']}")
    if pairs == 1:
        return
    medians = {}
    for arm, group in (("continuous", full), ("reuse", reuse)):
        times = [int(row["analysisMs"]) for row in group]
        medians[arm] = median(times)
        print(f"WIDER_PLAYBACK_TIMING arm={arm} median_ms={medians[arm]} slowest_ms={max(times)}")
        print_playback(group, f"wider_arm={arm}")
    # Keep measurements with stalls, but do not call them a smoothness pass.
    events = sum(int(row[key]) for row in reuse for key in ("scanBuffer", "scanGaps"))
    print(f"WIDER_PLAYBACK_REUSE_BUFFER_OR_GAP_EVENTS={events}")
    print(f"WIDER_PLAYBACK_RETRY_REDUCTION_PCT={100 * (1 - medians['reuse'] / medians['continuous']):.2f}")


def conflicting_pictures(source):
    # Three long cuts contain contradictory offsets with no shared global shift.
    # Padding handles the beginning/end and never enters the scored regions.
    pad = 2 * FPS * GRID
    padded = pictures(8128, 2 * FPS) + source + pictures(8129, 2 * FPS)
    section = len(source) // 3
    if len(source) % (3 * GRID * FPS):
        raise ValueError("Need three equal whole-second regions")
    return b"".join(
        padded[pad + region * section - shift * GRID:pad + (region + 1) * section - shift * GRID]
        for region, shift in enumerate(EDIT_SHIFTS)
    )


def verify_conflict(reference, edited):
    section = len(reference) // 3
    for region, expected in enumerate(EDIT_SHIFTS):
        center = section * region + section // 2
        left, right = center - 4 * FPS * GRID, center + 4 * FPS * GRID
        difference = {
            shift: mean_pixel_difference(reference[left:right], edited[left + shift * GRID:right + shift * GRID])
            for shift in EDIT_SHIFTS
        }
        if difference[expected] > 6 or any(value < 30 for shift, value in difference.items() if shift != expected):
            raise ValueError(f"Conflicting picture control did not retain the intended shifts: {difference}")
        print(f"edited-offsets.mp4: region={region} offset_ms={expected * 1000 / FPS:.0f} "
              f"grey_difference={difference[expected]:.2f}; other two offsets excluded")


def generate_playback(out, profile, extend=False):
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
    if extend:
        # One trial keeps the same native player through two full comparisons.
        # Keep it fed for the entire 240 s test limit without replay seeks.
        extended = out / "wider-partial-playback.mp4"
        copies = 4
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-n", "-stream_loop", str(copies - 1),
            "-i", str(playback), "-map", "0:v:0", "-c:v", "copy", "-movflags", "+faststart", str(extended),
        ], check=True, timeout=30)
        count = FPS * seconds
        check_video(extended, count * copies, profile)
        hashes = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_packets",
                  "-show_data_hash", "sha256", "-show_entries", "packet=data_hash", "-of", "csv=p=0"]
        original = subprocess.check_output([*hashes, str(playback)], timeout=20).splitlines()
        repeated = subprocess.check_output([*hashes, str(extended)], timeout=20).splitlines()
        if len(original) != count or repeated != original * copies:
            raise ValueError("Extending playback changed the original coded pictures")
        print(f"WIDER_PARTIAL_PLAYBACK=VERIFIED seconds={seconds * copies} packets={len(repeated)} identical_copies={copies}")


def generate_wider_fixtures(out):
    out.mkdir()
    fps, frames = 60, 2166  # 36.1 s: reset the Quick sampling grid off the Wider phase.
    delay = 27 * fps
    source = pictures(1917, frames)
    far = pictures(4860, delay) + source
    encode(out / "reference.mp4", source, SMALL, fps=fps, reordered=True)
    encode(out / "shift-27s.mp4", far, SMALL, fps=fps, reordered=True)
    a = decode_checked(out / "reference.mp4", frames, SMALL, fps)
    b = decode_checked(out / "shift-27s.mp4", frames + delay, SMALL, fps)
    correct = mean_pixel_difference(a, b[delay * GRID:])
    wrong = mean_pixel_difference(a[:-4 * GRID], b[(delay + 4) * GRID:])
    if correct > 6 or wrong < 30:
        raise ValueError(f"60 fps shift control failed (correct={correct:.2f}, wrong={wrong:.2f})")
    pts = subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "packet=pts", "-of", "csv=p=0", str(out / "reference.mp4"),
    ], text=True, timeout=20)
    times = [int(t.strip()) for t in pts.splitlines() if t.strip()]
    if len(times) != frames or not any(a > b for a, b in zip(times, times[1:])):
        raise ValueError("60 fps control must actually include reordered packets")
    print(f"WIDER_60FPS_CONTROL=PASS frames={frames} delay_frames={delay} correct={correct:.2f} wrong={wrong:.2f}")


def wider_observation_source(source):
    """Add observation hooks to a copy of the exact pinned decoder."""
    def replace(before, after):
        nonlocal source
        if source.count(before) != 1:
            raise ValueError("Wider overlay does not match the pinned source")
        source = source.replace(before, after, 1)

    for result in ("StackPictureReadResult", "StackPictureSamples"):
        replace(f"        allowLocalAvc: Boolean = true,\n    ): {result} {{",
                f"        allowLocalAvc: Boolean = true,\n"
                f"        cloudRaw: CloudRawPictureRead? = null,\n    ): {result} {{")
    replace("decode(file, search, reference, allowLocalAvc)",
            "decode(file, search, reference, allowLocalAvc, cloudRaw)")
    replace("val windows = if (reference == null)", "val windows = cloudRaw?.windows ?: if (reference == null)")
    replace("val windowFrames = ArrayList<StackPictureFrame>()",
            "val windowFrames = ArrayList<StackPictureFrame>()\n"
            "                val cloudAttempt = cloudRaw?.let { CloudRawPictureAttempt(window, it.rawOnly, it.onFrame) }")
    replace("windowFrames, batchBuffers = useLocal)\n                    ) throw IncompleteLocalDecode()",
            "windowFrames, batchBuffers = useLocal, cloudAttempt = cloudAttempt)\n"
            "                    ) throw IncompleteLocalDecode()\n"
            """                    if (cloudAttempt != null) {
                        currentCoroutineContext().ensureActive()
                        cloudAttempt.markComplete()
                        requireNotNull(cloudRaw).blocks += cloudAttempt
                    }""")
    replace("        batchBuffers: Boolean,\n    ): Boolean {",
            "        batchBuffers: Boolean,\n        cloudAttempt: CloudRawPictureAttempt?,\n    ): Boolean {")
    replace("val submittedTimes = if (batchBuffers)", "val submittedTimes = if (batchBuffers || cloudAttempt != null)")
    replace("val returnedTimes = if (batchBuffers)", "val returnedTimes = if (batchBuffers || cloudAttempt != null)")
    replace("            if (!inputDone) {\n                if (time in start until end)",
            "            if (!inputDone) {\n                if (cloudAttempt != null) cloudAttempt.packets++\n"
            "                if (time in start until end)")
    replace("                    sampler.offer(time - clipStartUs, luma)",
            "                    cloudAttempt?.retain(time - clipStartUs, luma)\n"
            "                    if (cloudAttempt?.rawOnly != true) sampler.offer(time - clipStartUs, luma)")
    replace("(!batchBuffers || stackPictureOutputComplete(requireNotNull(submittedTimes), requireNotNull(returnedTimes)))",
            "(submittedTimes == null || stackPictureOutputComplete(submittedTimes, requireNotNull(returnedTimes)))")
    source += """

// Generated diagnostic types, only in this disposable checkout.
internal class CloudRawPictureRead(
    val windows: List<StackPictureWindow>? = null,
    val rawOnly: Boolean = false,
    val onFrame: ((CloudRawPictureAttempt) -> Unit)? = null,
) {
    val blocks = ArrayList<CloudRawPictureAttempt>()
}
internal class CloudRawPictureAttempt(
    val window: StackPictureWindow,
    val rawOnly: Boolean,
    private val onFrame: ((CloudRawPictureAttempt) -> Unit)?,
) {
    val frames = ArrayList<CloudRawPicture>()
    var packets = 0
    var complete = false
        private set

    fun retain(timeUs: Long, luma: FloatArray) {
        check(!complete && frames.size < 16_000)
        frames += CloudRawPicture(timeUs, ByteArray(luma.size) { luma[it].toInt().toByte() })
        onFrame?.invoke(this)
    }

    fun markComplete() {
        check(!complete && frames.isNotEmpty() && packets > 0)
        complete = true
    }
}
internal data class CloudRawPicture(val timeUs: Long, val luma: ByteArray)
"""
    return source


def wider_user_source(source):
    """Instrument the exact estimator call, not the controller's timeout or the matcher."""
    source = wider_observation_source(source)

    def replace(before, after):
        nonlocal source
        if source.count(before) != 1:
            raise ValueError("User Wider fixture does not match the pinned decoder")
        source = source.replace(before, after, 1)

    replace("val referenceRead = readSamples(primary, search)",
            "val referenceRead = cloudUserRead(primary, search, null)")
    replace("when (val read = readSamples(file, search, reference.windows))",
            "when (val read = cloudUserRead(file, search, reference.windows))")
    replace("    internal suspend fun readSamples(",
            """    private suspend fun cloudUserRead(file: MediaFile, search: StackPictureSearch,
        reference: List<StackPictureWindow>?): StackPictureReadResult {
        val read = CloudUserWiderRead.action ?: return readSamples(file, search, reference)
        return read(this, file, search, reference)
    }

    internal suspend fun readSamples(""")
    replace("        fun drainOutput(waitUs: Long): Boolean", "        suspend fun drainOutput(waitUs: Long): Boolean")
    replace("    fun retain(timeUs: Long, luma: FloatArray)", "    suspend fun retain(timeUs: Long, luma: FloatArray)")
    replace("    val onFrame: ((CloudRawPictureAttempt) -> Unit)?", "    val onFrame: (suspend (CloudRawPictureAttempt) -> Unit)?")
    replace("    private val onFrame: ((CloudRawPictureAttempt) -> Unit)?",
            "    private val onFrame: (suspend (CloudRawPictureAttempt) -> Unit)?")
    return source + """
internal object CloudUserWiderRead {
    @Volatile var action: (suspend (StackPictureAlign, MediaFile, StackPictureSearch,
        List<StackPictureWindow>?) -> StackPictureReadResult)? = null
}
"""


def prepare_review(directory):
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise ValueError("Review fixtures are restricted to the disposable GitHub runner")
    source = Path(os.environ["GITHUB_WORKSPACE"]).resolve() / "greater-art-source/greater-art"
    tests = source / "app/src/test/java/com/local/listentomusic/playback"
    kit = Path(__file__).with_name("CloudPictureProbeTest.kt").read_text(encoding="utf-8")
    def section(name):
        start = f"/* GA_REVIEW_{name}_BEGIN\n"
        stop = f"\nGA_REVIEW_{name}_END */"
        if kit.count(start) != 1 or kit.count(stop) != 1:
            raise ValueError(f"Missing or duplicate fixture: {name}")
        return kit.split(start, 1)[1].split(stop, 1)[0] + "\n"
    tests.mkdir(parents=True, exist_ok=True)
    with (tests / "PictureReviewApplyOracle.java").open("x", encoding="utf-8") as out:
        out.write("package com.local.listentomusic.playback;\n\n" + section("ORACLE"))
    with (tests / "CloudPictureReviewFreshnessTest.java").open("x", encoding="utf-8") as out:
        out.write("""package com.local.listentomusic.playback;

public final class CloudPictureReviewFreshnessTest {
    @org.junit.Test public void rejectsStalePictureApply() throws Exception {
        PictureReviewApplyOracle.main(new String[0]);
    }
}
""")
    with (directory / "picture-review-guard.patch").open("x", encoding="utf-8") as out:
        out.write(section("PATCH"))


def verified_stack_remux(original, output, count, fps=FPS):
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-n", "-i", str(original),
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-shortest",
        "-movflags", "+faststart", str(output),
    ], check=True, timeout=80)
    check_video(output, count, HD, fps=fps)
    packet_receipt = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_packets",
                      "-show_data_hash", "sha256", "-show_entries", "packet=pts_time,dts_time,duration_time,data_hash",
                      "-of", "csv=p=0"]
    a = subprocess.check_output([*packet_receipt, str(original)], timeout=15)
    b = subprocess.check_output([*packet_receipt, str(output)], timeout=15)
    if a != b or len(a.splitlines()) != count:
        raise ValueError("Adding silent audio changed a coded picture or timestamp")
    print(f"STACK_FLOW_VIDEO_PAYLOADS=IDENTICAL file={original.name} frames={count}")


def prepare_stack_flow(directory, user_wider=False):
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise ValueError("Stack fixtures are restricted to the disposable GitHub runner")
    source = Path(os.environ["GITHUB_WORKSPACE"]).resolve() / "greater-art-source/greater-art"
    assets = source / "app/src/androidTest/assets/ga-cloud-picture"
    tests = source / "app/src/androidTest/java/com/local/listentomusic/playback"
    kit = Path(__file__).with_name("CloudPictureProbeTest.kt").read_text(encoding="utf-8")
    def payload(label):
        start, stop = f"/* GA_{label}_BEGIN\n", f"\nGA_{label}_END */"
        if kit.count(start) != 1 or kit.count(stop) != 1:
            raise ValueError(f"Missing or duplicate fixture: {label}")
        return kit.split(start, 1)[1].split(stop, 1)[0] + "\n"
    test = payload("STACK_FLOW_TEST")
    if user_wider:
        method_anchor = "    private fun mountStack("
        import_anchor = "import android.content.ComponentName\n"
        if test.count(method_anchor) != 1 or test.count(import_anchor) != 1:
            raise ValueError("User Wider fixture expects the pinned Stack UI test template")
        test = test.replace(method_anchor, payload("WIDER_USER_METHOD") + "\n" + method_anchor, 1)
        test = test.replace(import_anchor, import_anchor + """import android.content.Context
import android.media.MediaExtractor
import android.media.MediaFormat
import java.security.MessageDigest
import java.util.concurrent.ConcurrentHashMap
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.withContext
""", 1)
        test += "\n" + payload("WIDER_USER_PROBE")
        decoder = source / "app/src/main/java/com/local/listentomusic/playback/StackPictureAlign.kt"
        decoder.write_text(wider_user_source(decoder.read_text(encoding="utf-8")), encoding="utf-8")
    with (tests / "CloudStackPictureFlowTest.kt").open("x", encoding="utf-8") as out:
        out.write(test)
    for name, label in (("picture-review-guard.patch", "REVIEW_PATCH"), ("picture-live-transport.patch", "STACK_FLOW_PATCH")):
        with (directory / name).open("x", encoding="utf-8") as out:
            out.write(payload(label))
    output = assets / "stack-flow"
    output.mkdir()
    for name, count in (("reference.mp4", 1728), ("shift-500ms.mp4", 1740)):
        verified_stack_remux(assets / "hd" / name, output / name, count)


def verify_stack_flow_receipt(path, phase):
    records = [line[len("STACK_FLOW_RECEIPT "):] for line in path.read_text(encoding="utf-8").splitlines()
               if line.startswith("STACK_FLOW_RECEIPT ")]
    if len(records) != (1 if phase == "baseline" else 2):
        raise ValueError("Missing or duplicate completed Stack flows")
    rows = [dict(item.split("=", 1) for item in record.split()) for record in records]
    if len({row["pid"] for row in rows}) != len(rows):
        raise ValueError("The Stack phases shared an app process")
    row = rows[-1]
    if (row["sourceWidth"] != "1920" or row["sourceHeight"] != "1080"
            or not abs(float(row["appliedUs"]) - 500_000) <= 2_000
            or row["soundPauseCancel"] != "true" or row["pictureCancel"] != "true"
            or not 1 <= int(row["elapsedWithGateMs"]) <= 48_000):
        raise ValueError("Full-resolution view, Apply, cancellation or Quick timeout controls failed")
    wants_video = phase == "candidate"
    if any(row[key] != str(wants_video).lower() for key in ("queuedVideo", "decodeVideo", "pictureCancelPlaying")):
        raise ValueError("The expected native video result was not reproduced")
    if (wants_video and int(row["pauseEvents"]) != 0) or (not wants_video and int(row["pauseEvents"]) < 1):
        raise ValueError("Unexpected transport state during picture analysis")
    print(f"STACK_FLOW_{phase.upper()}=QUALIFIED " + records[-1])


def verify_user_wider(path):
    prefix = "WIDER_FLOW_RECEIPT "
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.startswith(prefix):
            continue
        fields = [part.split("=", 1) for part in line[len(prefix):].split()]
        row = dict(fields)
        if len(row) != len(fields):
            raise ValueError("Duplicate Wider receipt field")
        rows.append(row)
    if [row["phase"] for row in rows] != ["full", "reuse", "changed"] or len({row["pid"] for row in rows}) != 3:
        raise ValueError("Expected separate full, reuse, and changed-source Stack processes")
    expected = {"full": ("0,0", "false,false"), "reuse": ("3,1", "false,false"), "changed": ("3,0", "false,true")}
    full, reuse, changed = rows
    for row in rows:
        if (not 44_500 <= int(row["quickMs"]) <= 55_000 or not 0 < int(row["widerMs"]) <= 110_000
                or row["cut"] != "8" or row["completed"] != "3,1"
                or any(row[k] != "true" for k in ("timeout", "manualWider", "interruptedReread", "beforeApplyUnset"))
                or row["video"] != "true,true" or row["paused"] != "0"
                or not abs(float(row["proposedUs"]) - 500_000) <= 2_000
                or row["proposedUs"] != row["appliedUs"]
                or row["rawCount"] != "1728,1740"
                or (row["reused"], row["stale"]) != expected[row["phase"]]):
            raise ValueError(f"Missing or incorrect Stack Wider behavior: {row['phase']}")
        for field in ("raw", "scored"):
            hashes = row[field].split(",")
            if row[field] != full[field] or len(hashes) != 2 or not all(re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes):
                raise ValueError(f"Native pictures changed after Wider retry: {field} {row['phase']}")
        if row["proposedUs"] != full["proposedUs"]:
            raise ValueError("Wider retry changed the known reviewed offset")
    full_counts, reuse_counts, changed_counts = [tuple(map(int, row["packets"].split(","))) for row in rows]
    if (full_counts != (1728, 1740) or len(reuse_counts) != 2
            or not all(0 < gap < original for gap, original in zip(reuse_counts, full_counts, strict=True))
            or changed_counts != (reuse_counts[0], full_counts[1])):
        raise ValueError("Retry did not reduce real packet reads, or it reused changed companion frames")
    print("WIDER_USER_FLOW=PASS (synthetic Stack UI with real deadline, exact frames and changed-source control)")


def verify_wider_partial(path):
    prefix = "WIDER_PARTIAL_RECEIPT "
    rows = [dict(field.split("=", 1) for field in line[len(prefix):].split())
            for line in path.read_text(encoding="utf-8").splitlines() if line.startswith(prefix)]
    if [row["case"] for row in rows] != ["wider60", "hd"] or len({row["pid"] for row in rows}) != 2:
        raise ValueError("Missing distinct high-cadence and 1080p native trials")
    for row, counts, expected in zip(rows, ((2166, 3786), (1728, 1740)), (27_000_000.0, 500_000.0), strict=True):
        observed = tuple(map(int, row["rawCount"].split(",")))
        full_packets = tuple(map(int, row["fullPackets"].split(",")))
        retry_packets = tuple(map(int, row["retryPackets"].split(",")))
        if (row["completed"] != "1" or row["interruptedFrames"] != "8" or row["rejectedPartial"] != "true"
                or row["interruptionReDecoded"] != "true" or observed != counts
                or not 0 < int(row["seedMs"]) <= 45_000 or min(int(row[key]) for key in ("fullMs", "retryMs")) <= 0
                or not abs(float(row["baselineUs"]) - expected) <= 2_000
                or float(row["retryUs"]) != float(row["baselineUs"])
                or len(full_packets) != 2 or len(retry_packets) != 2
                or not all(0 < retry < full and full >= frames
                           for retry, full, frames in zip(retry_packets, full_packets, counts, strict=True))):
            raise ValueError("Interrupted Quick reuse did not preserve the full Wider result or reduce packet reads")
        for field in ("Raw", "Scored"):
            hashes = row["full" + field].split(",")
            if (row["full" + field] != row["retry" + field] or len(hashes) != 2
                    or not all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in hashes)):
                raise ValueError("Native frame evidence changed after the interrupted Quick scan")
        if row["case"] == "hd":
            for phase in ("full", "retry"):
                if any(int(row[phase + key]) <= 0 for key in ("Ms", "Position", "Rendered", "Ui")) or any(
                    int(row[phase + key]) < 0 for key in ("Dropped", "Missed", "Missing", "Buffer", "Gaps")
                ):
                    raise ValueError("Missing contemporaneous native playback")
        print(f"WIDER_PARTIAL_PARITY=PASS case={row['case']} offsetUs={row['retryUs']} "
              f"fullPackets={row['fullPackets']} retryPackets={row['retryPackets']}")


def complete_quick_source(source):
    """Instrument exact whole-scan entry point, without changing the matcher."""
    def replace(before, after):
        nonlocal source
        if source.count(before) != 1:
            raise ValueError("Complete Quick overlay does not match the pinned source")
        source = source.replace(before, after, 1)

    replace(
        "    data class Result(val matches:",
        """    internal var cloudQuickPreferLocal = true
    internal var cloudQuickReadObserver: ((StackPictureReadResult, Long) -> Unit)? = null
    internal var cloudQuickRawOutputs = 0
        private set

    private suspend fun cloudQuickRead(file: MediaFile, search: StackPictureSearch,
        reference: List<StackPictureWindow>? = null): StackPictureReadResult {
        val observer = cloudQuickReadObserver ?: return readSamples(file, search, reference)
        val start = SystemClock.elapsedRealtime()
        return readSamples(file, search, reference, allowLocalAvc = cloudQuickPreferLocal).also {
            observer(it, SystemClock.elapsedRealtime() - start)
        }
    }

    data class Result(val matches:""",
    )
    replace("val referenceRead = readSamples(primary, search)",
            "val referenceRead = cloudQuickRead(primary, search)")
    replace("when (val read = readSamples(file, search, reference.windows))",
            "when (val read = cloudQuickRead(file, search, reference.windows))")
    replace("                val time = info.presentationTimeUs\n",
            "                val time = info.presentationTimeUs\n"
            "                if (info.size > 0 && cloudQuickReadObserver != null) cloudQuickRawOutputs++\n")
    return source


def quick_stage_source(source, types):
    """Observe nonoverlapping portions of the unchanged serial Quick estimator."""
    def replace(before, after, count=1):
        nonlocal source
        if source.count(before) != count:
            raise ValueError(f"Quick timing overlay cannot bind {before.splitlines()[0]}")
        source = source.replace(before, after)

    replace("    data class Result(val matches:",
            "    internal var cloudQuickStages: CloudQuickStages? = null\n\n    data class Result(val matches:")
    replace("val anchors = prepareStackPictureReference(reference.frames) { analysisContext.ensureActive() }",
            """val timing = cloudQuickStages?.current()
            val anchors = timing.measure(CloudQuickStage.SCORE) {
                timing?.scored = reference.frames.size
                prepareStackPictureReference(reference.frames) { analysisContext.ensureActive() }
                    .also { if (timing != null) timing.scoreDone = true }
            }""")
    replace("""is StackPictureReadResult.Ready -> estimateStackPictureOffset(anchors, read.samples.frames, search) {
                        analysisContext.ensureActive()
                    }?.let""",
            """is StackPictureReadResult.Ready -> run {
                        val attempt = cloudQuickStages?.current()
                        attempt.measure(CloudQuickStage.SCORE) {
                            attempt?.scored = read.samples.frames.size
                            estimateStackPictureOffset(anchors, read.samples.frames, search) { analysisContext.ensureActive() }
                                .also { if (attempt != null) attempt.scoreDone = true }
                        }
                    }?.let""")
    replace("""        val (read, timeout) = boundedStackPictureRead<StackPictureReadResult> { acquired ->
            withContext(Dispatchers.IO) {
                OfflineAnalysisBudget.mutex.withLock {
                    acquired()""",
            """        val timing = cloudQuickStages?.begin()
        try {
        val (read, timeout) = boundedStackPictureRead<StackPictureReadResult> { acquired ->
            val dispatched = if (timing != null) SystemClock.elapsedRealtimeNanos() else 0L
            withContext(Dispatchers.IO) {
                timing?.elapsed(CloudQuickStage.IO_DISPATCH, dispatched)
                val waiting = if (timing != null) SystemClock.elapsedRealtimeNanos() else 0L
                OfflineAnalysisBudget.mutex.withLock {
                    timing?.elapsed(CloudQuickStage.MUTEX, waiting)
                    acquired()""")
    replace("""        return result
    }

    private suspend fun decode(""",
            """        timing?.capture(result)
        return result
        } finally {
            timing?.finish()
        }
    }

    private suspend fun decode(""")
    # Keep the pinned read body intact inside the cancellation-safe timer.
    read_start = source.index("        val (read, timeout) = boundedStackPictureRead")
    read_end = source.index("        } finally {\n            timing?.finish()", read_start)
    source = source[:read_start] + "".join("    " + line if line.strip() else line
                                             for line in source[read_start:read_end].splitlines(keepends=True)) + source[read_end:]
    replace("val extractor = MediaExtractor()", "val timing = cloudQuickStages?.current()\n        val extractor = MediaExtractor()")
    replace("try { extractor.openMedia(context, file.sourcePath) }",
            "try { timing.measure(CloudQuickStage.SOURCE_OPEN) { extractor.openMedia(context, file.sourcePath) } }")
    replace("MediaCodec.createByCodecName(it.name)",
            "timing.measure(CloudQuickStage.CODEC_CREATE) { MediaCodec.createByCodecName(it.name) }")
    replace("MediaCodec.createDecoderByType(mime)",
            "timing.measure(CloudQuickStage.CODEC_CREATE) { MediaCodec.createDecoderByType(mime) }", count=2)
    replace("""                decoder.configure(format, null, null, 0)
                decoder.start()
                decoderNames += decoder.name""",
            """                timing.measure(CloudQuickStage.CODEC_START) {
                    decoder.configure(format, null, null, 0)
                    decoder.start()
                }
                if (timing != null) {
                    val route = if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) "unknown"
                        else if (decoder.codecInfo.isSoftwareOnly) "software" else "platform"
                    timing.codecs.add("${decoder.name}:$route")
                }
                decoderNames += decoder.name""")
    replace("if (attempts > 0 && !fresh) decoder.flush()",
            "if (attempts > 0 && !fresh) timing.measure(CloudQuickStage.FLUSH) { decoder.flush() }")
    replace("if (start > 0 || attempts > 0) extractor.seekTo(start, MediaExtractor.SEEK_TO_PREVIOUS_SYNC)",
            """if (start > 0 || attempts > 0) timing.measure(CloudQuickStage.SEEK) {
                        extractor.seekTo(start, MediaExtractor.SEEK_TO_PREVIOUS_SYNC)
                    }""")
    replace("if (useLocal) syncProbe = seekToLocalAvcIdr(extractor, requireNotNull(syncProbe))",
            """if (useLocal) syncProbe = timing.measure(CloudQuickStage.IDR) {
                        seekToLocalAvcIdr(extractor, requireNotNull(syncProbe))
                    }""")
    replace("                    attempts++\n", "                    attempts++\n                    if (timing != null) timing.windowAttempts++\n")
    replace("                windowFrames\n", "                if (timing != null) timing.windowsDone++\n                windowFrames\n")
    replace("                    failed?.release()", "                    timing.measure(CloudQuickStage.CODEC_RELEASE) { failed?.release() }")
    replace("                        decoder.release()", "                        timing.measure(CloudQuickStage.CODEC_RELEASE) { decoder.release() }")
    replace("try { codec?.release() } finally { extractor.release() }",
            "try { timing.measure(CloudQuickStage.CODEC_RELEASE) { codec?.release() } } finally { extractor.release() }")
    replace("var inputDone = false", "val timing = cloudQuickStages?.current()\n        var inputDone = false")
    replace("stackPictureFrame(time, pixels)?.let(frames::add)",
            """stackPictureFrame(time, pixels)?.let { frame ->
                frames.add(frame)
                if (timing != null) timing.samplesObserved++
            }""")
    for direction, call in (("INPUT", "decoder.dequeueInputBuffer(waitUs)"),
                            ("OUTPUT", "decoder.dequeueOutputBuffer(info, waitUs)")):
        replace(f"val index = {call}", f"""val index = timing.dequeue(CloudQuickStage.{direction}_STATUS,
                CloudQuickStage.{direction}_EMPTY) {{ {call} }}""")
    replace("else extractor.readSampleData(requireNotNull(decoder.getInputBuffer(index)), 0)",
            """else {
                    val input = timing.measure(CloudQuickStage.GET_INPUT) { requireNotNull(decoder.getInputBuffer(index)) }
                    timing.measure(CloudQuickStage.EXTRACT_READ) { extractor.readSampleData(input, 0) }
                }""")
    replace("""            decoder.queueInputBuffer(index, 0, size.coerceAtLeast(0), time.coerceAtLeast(0),
                if (inputDone) MediaCodec.BUFFER_FLAG_END_OF_STREAM else 0)
            if (!inputDone) {""",
            """            timing.measure(CloudQuickStage.QUEUE) {
                decoder.queueInputBuffer(index, 0, size.coerceAtLeast(0), time.coerceAtLeast(0),
                    if (inputDone) MediaCodec.BUFFER_FLAG_END_OF_STREAM else 0)
            }
            if (!inputDone) {
                if (timing != null) timing.packets++""")
    replace("\n                extractor.advance()", "\n                timing.measure(CloudQuickStage.EXTRACT_ADVANCE) { extractor.advance() }")
    replace("""                if (info.size == 0 || time !in start until end) return true
                returnedTimes?.add(time)
                val image = decoder.getOutputImage(index) ?: run { usableOutput = false; return true }
                image.use {""",
            """                if (info.size > 0 && timing != null) timing.decoded++
                if (info.size == 0 || time !in start until end) return true
                if (timing != null) timing.inWindow++
                returnedTimes?.add(time)
                val image = timing.measure(CloudQuickStage.GET_IMAGE) { decoder.getOutputImage(index) }
                    ?: run { usableOutput = false; return true }
                timing.measure(CloudQuickStage.FRAME_SAMPLE) {
                image.use {""")
    replace("""                    sampler.offer(time - clipStartUs, luma)
                }
            } finally {
                decoder.releaseOutputBuffer(index, false)""",
            """                    sampler.offer(time - clipStartUs, luma)
                }
                }
            } finally {
                timing.measure(CloudQuickStage.RELEASE_OUTPUT) { decoder.releaseOutputBuffer(index, false) }""")
    sample_start = source.index("                image.use {")
    sample_end = source.index("                }\n                }\n            } finally", sample_start)
    source = source[:sample_start] + "".join("    " + line
                                               for line in source[sample_start:sample_end].splitlines(keepends=True)) + (
        "    " + source[sample_end:]
    )
    replace("        sampler.finish()", "        timing.measure(CloudQuickStage.FRAME_SAMPLE) { sampler.finish() }")
    return source + "\n\n" + types


def platform_worker_source(source):
    """Compare the same Quick call with one or two native reads in flight."""
    source = complete_quick_source(source)

    def replace(before, after):
        nonlocal source
        if source.count(before) != 1:
            raise ValueError("Platform worker overlay does not match the pinned source")
        source = source.replace(before, after, 1)

    replace("import java.nio.ByteBuffer\n", """import java.nio.ByteBuffer
import java.util.concurrent.atomic.AtomicInteger
import kotlinx.coroutines.async
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
""")
    replace("((StackPictureReadResult, Long) -> Unit)?", "((String, StackPictureReadResult, Long) -> Unit)?")
    replace("    internal var cloudQuickRawOutputs = 0\n        private set", """    internal var cloudQuickWorkers = 1
    private val cloudQuickOutputs = AtomicInteger()
    private val cloudQuickDecoding = AtomicInteger()
    private val cloudQuickMax = AtomicInteger()
    internal val cloudQuickRawOutputs get() = cloudQuickOutputs.get()
    internal val cloudQuickActive get() = cloudQuickDecoding.get()
    internal val cloudQuickPeak get() = cloudQuickMax.get()""")
    replace("        reference: List<StackPictureWindow>? = null): StackPictureReadResult {",
            "        reference: List<StackPictureWindow>? = null, ownsPermit: Boolean = false): StackPictureReadResult {")
    replace("return readSamples(file, search, reference, allowLocalAvc = cloudQuickPreferLocal).also {",
            "return readSamples(file, search, reference, allowLocalAvc = cloudQuickPreferLocal, cloudOwnsWorkerPermit = ownsPermit).also {")
    replace("observer(it, SystemClock.elapsedRealtime() - start)",
            "observer(file.path, it, SystemClock.elapsedRealtime() - start)")
    begin = "            for ((index, file) in companions.withIndex()) {\n"
    end = "\n        }\n        val timedOut"
    if source.count(begin) != 1 or source.count(end) != 1:
        raise ValueError("Missing exact serial Quick loop")
    start_at = source.index(begin)
    loop = source[start_at:source.index(end, start_at)]
    read = "when (val read = cloudQuickRead(file, search, reference.windows))"
    if loop.count(read) != 1:
        raise ValueError("Missing exact companion read")
    loop = loop.replace(read, "when (val read = pending?.get(index)?.await() ?: cloudQuickRead(file, search, reference.windows))")
    source = source[:start_at] + """            coroutineScope {
                val pending = if (cloudQuickWorkers == 2 && cloudQuickReadObserver != null && search == StackPictureSearch.QUICK) {
                    val gate = Semaphore(2)
                    companions.map { file ->
                        async { gate.withPermit { cloudQuickRead(file, search, reference.windows, ownsPermit = true) } }
                    }
                } else null
""" + "\n".join("    " + line for line in loop.splitlines()) + "\n            }" + source[source.index(end, start_at):]
    replace("""        allowLocalAvc: Boolean = true,
    ): StackPictureReadResult {""", """        allowLocalAvc: Boolean = true,
        cloudOwnsWorkerPermit: Boolean = false,
    ): StackPictureReadResult {""")
    replace("""            withContext(Dispatchers.IO) {
                OfflineAnalysisBudget.mutex.withLock {
                    acquired()
                    try {
""", """            withContext(Dispatchers.IO) {
                suspend fun readNative(): StackPictureReadResult {
                    acquired()
                    return try {
""")
    replace("""                    }
                }
            }
        }
        val result = read ?: StackPictureReadResult.Failed(requireNotNull(timeout))""", """                    }
                }
                if (cloudOwnsWorkerPermit) readNative() else OfflineAnalysisBudget.mutex.withLock { readNative() }
            }
        }
        val result = read ?: StackPictureReadResult.Failed(requireNotNull(timeout))""")
    replace("cloudQuickRawOutputs++", "cloudQuickOutputs.incrementAndGet()")
    begin = "        while (!outputDone) {\n            if (batchBuffers)"
    end = "        sampler.finish()\n"
    if source.count(begin) != 1 or source.count(end) != 1:
        raise ValueError("Missing exact native feed and drain loop")
    start_at = source.index(begin)
    end_at = source.index(end, start_at)
    loop = source[start_at:end_at]
    return source[:start_at] + """        val observe = cloudQuickReadObserver != null
        if (observe) cloudQuickMax.accumulateAndGet(cloudQuickDecoding.incrementAndGet()) { a, b -> maxOf(a, b) }
        try {
""" + "".join("    " + line for line in loop.splitlines(keepends=True)) + """        } finally {
            if (observe) cloudQuickDecoding.decrementAndGet()
        }
""" + source[end_at:]


def image_surface_source(source):
    """Use Android's YUV ImageReader as an alternate offscreen output."""
    source = complete_quick_source(source)

    def replace(before, after):
        nonlocal source
        if source.count(before) != 1:
            raise ValueError("ImageReader overlay does not match the pinned decoder")
        source = source.replace(before, after, 1)

    replace("import android.media.MediaExtractor\n", "import android.media.MediaExtractor\nimport android.media.ImageReader\n")
    replace("import android.os.SystemClock\n",
            "import android.os.Handler\nimport android.os.HandlerThread\nimport android.os.SystemClock\n")
    replace("import java.nio.ByteBuffer\n",
            "import java.nio.ByteBuffer\nimport java.util.concurrent.Semaphore\nimport java.util.concurrent.TimeUnit\n")
    replace("    internal var cloudQuickPreferLocal = true\n",
            """    internal var cloudQuickPreferLocal = true
    internal var cloudUseImageReader = false
    internal val cloudSurfacePts = mutableListOf<Long>()
""")
    replace("        var codec: MediaCodec? = null\n",
            "        var codec: MediaCodec? = null\n        var outputReader: CloudStackImageReader? = null\n")
    replace("            extractor.selectTrack(track)\n",
            """            if (cloudUseImageReader) {
                check(!allowLocalAvc && Build.VERSION.SDK_INT == 36 && Build.HARDWARE == "ranchu")
                format.setInteger(MediaFormat.KEY_ALLOW_FRAME_DROP, 0)
                outputReader = CloudStackImageReader(format.getInteger(MediaFormat.KEY_WIDTH), format.getInteger(MediaFormat.KEY_HEIGHT))
            }
            extractor.selectTrack(track)
""")
    replace("decoder.configure(format, null, null, 0)", "decoder.configure(format, outputReader?.surface, null, 0)")
    replace("clipStartUs, rotation, windowFrames, batchBuffers = useLocal)",
            "clipStartUs, rotation, windowFrames, batchBuffers = useLocal, outputReader = outputReader)")
    replace("            try { codec?.release() } finally { extractor.release() }\n",
            "            try { codec?.release() } finally {\n"
            "                try { outputReader?.close() } finally { extractor.release() }\n"
            "            }\n")
    replace("        batchBuffers: Boolean,\n    ): Boolean {",
            "        batchBuffers: Boolean,\n        outputReader: CloudStackImageReader?,\n    ): Boolean {")
    replace("            if (index < 0) return index != MediaCodec.INFO_TRY_AGAIN_LATER\n",
            "            if (index < 0) return index != MediaCodec.INFO_TRY_AGAIN_LATER\n"
            "            var releasedToReader = false\n")
    replace("                returnedTimes?.add(time)\n"
            "                val image = decoder.getOutputImage(index) ?: run { usableOutput = false; return true }\n",
            """                if (cloudQuickReadObserver != null) cloudSurfacePts += time - clipStartUs
                returnedTimes?.add(time)
                val image = (if (outputReader == null) decoder.getOutputImage(index) else {
                    decoder.releaseOutputBuffer(index, time * 1_000L)
                    releasedToReader = true
                    outputReader.take(time) { analysisContext.ensureActive() }
                }) ?: run { usableOutput = false; return true }
""")
    replace("                decoder.releaseOutputBuffer(index, false)\n",
            "                if (!releasedToReader) decoder.releaseOutputBuffer(index, false)\n")
    return source + """

/** One frame in flight; the timestamp binds its luma to the actual decoder output. */
private class CloudStackImageReader(width: Int, height: Int) : AutoCloseable {
    private val reader = ImageReader.newInstance(width, height, ImageFormat.YUV_420_888, 2)
    private val ready = Semaphore(0)
    private val callbacks = HandlerThread("ga-analysis-image-reader").apply { start() }
    val surface get() = reader.surface

    init {
        reader.setOnImageAvailableListener({ ready.release() }, Handler(callbacks.looper))
    }

    fun take(timeUs: Long, checkActive: () -> Unit): android.media.Image {
        val deadline = SystemClock.elapsedRealtime() + 1_000L
        while (!ready.tryAcquire(20, TimeUnit.MILLISECONDS)) {
            checkActive()
            if (SystemClock.elapsedRealtime() >= deadline) fail("No YUV image for output timestamp")
        }
        checkActive()
        val image = reader.acquireNextImage() ?: fail("ImageReader callback had no YUV image")
        if (image.timestamp != timeUs * 1_000L) {
            image.close()
            fail("ImageReader changed the output timestamp")
        }
        return image
    }

    private fun fail(message: String): Nothing {
        Log.w("GA-ImageSurface", message)
        error(message)
    }

    override fun close() {
        try {
            reader.setOnImageAvailableListener(null, null)
            reader.close()
        } finally {
            callbacks.quitSafely()
        }
    }
}
"""


def quick_callback_source(source, types):
    """Change buffer delivery only; both arms use the pinned extractor and sampler."""
    def replace(before, after):
        nonlocal source
        if source.count(before) != 1:
            raise ValueError(f"Callback overlay cannot bind {before.splitlines()[0]}")
        source = source.replace(before, after)

    replace("import android.os.Build\n", """import android.os.Build
import android.os.Handler
import android.os.HandlerThread
import kotlinx.coroutines.android.asCoroutineDispatcher
import kotlinx.coroutines.channels.Channel
import java.security.MessageDigest
""")
    replace("    data class Result(val matches:", """    internal var cloudUseCallbacks = false
    internal var cloudCallbackTrace: CloudCallbackTrace? = null

    data class Result(val matches:""")
    replace("        var codec: MediaCodec? = null\n", """        var codec: MediaCodec? = null
        var delivery: CloudCallbackDelivery? = null
""")
    replace("                codec = decoder\n                decoder.configure", """                codec = decoder
                delivery?.close()
                delivery = if (cloudUseCallbacks && search == StackPictureSearch.QUICK) CloudCallbackDelivery() else null
                delivery?.let { decoder.setCallback(it, it.handler) }
                decoder.configure""")
    replace("                    if (attempts > 0 && !fresh) decoder.flush()", """                    if (attempts > 0 && !fresh) {
                        val events = delivery
                        if (events == null) decoder.flush() else events.restart(decoder)
                    }""")
    replace("windowFrames, batchBuffers = useLocal)", "windowFrames, batchBuffers = useLocal, delivery = delivery)")
    replace("try { codec?.release() } finally { extractor.release() }", """try { codec?.release() } finally {
                try { delivery?.close() } finally { extractor.release() }
            }""")
    replace("        batchBuffers: Boolean,\n    ): Boolean {", """        batchBuffers: Boolean,
        delivery: CloudCallbackDelivery?,
    ): Boolean {
        val trace = cloudCallbackTrace
        if (trace != null) trace.windows++""")
    replace("""        fun feedInput(waitUs: Long): Boolean {
            analysisContext.ensureActive()
            val index = decoder.dequeueInputBuffer(waitUs)
            if (index < 0) return false
""", """        fun feedInput(index: Int): Boolean {
            analysisContext.ensureActive()
""")
    replace("""            if (!inputDone) {
                if (time in start until end)""", """            if (!inputDone) {
                trace?.packet(time)
                if (time in start until end)""")
    replace("""        fun drainOutput(waitUs: Long): Boolean {
            analysisContext.ensureActive()
            val index = decoder.dequeueOutputBuffer(info, waitUs)
            if (index < 0) return index != MediaCodec.INFO_TRY_AGAIN_LATER
""", """        fun drainOutput(index: Int, info: MediaCodec.BufferInfo): Boolean {
            analysisContext.ensureActive()
""")
    replace("""                val time = info.presentationTimeUs
""", """                val time = info.presentationTimeUs
                if (trace != null) {
                    if (outputDone) trace.eos++
                    if (info.size > 0) trace.decoded++
                }
""")
    replace("""                    sampler.offer(time - clipStartUs, luma)""",
            """                    trace?.picture(time - clipStartUs, luma)
                    sampler.offer(time - clipStartUs, luma)""")
    replace("""        while (!outputDone) {
            if (batchBuffers) {
                var progressed = false
                while (!outputDone && drainOutput(0L)) progressed = true
                while (!outputDone && !inputDone && feedInput(0L)) progressed = true
                if (!progressed && !outputDone) drainOutput(1_000L)
            } else {
                if (!inputDone) feedInput(10_000L)
                drainOutput(10_000L)
            }
        }
        sampler.finish()""", """        fun pollInput(waitUs: Long): Boolean {
            analysisContext.ensureActive()
            if (trace != null) trace.polls++
            val index = decoder.dequeueInputBuffer(waitUs)
            if (trace != null && index < 0) trace.emptyPolls++
            return index >= 0 && feedInput(index)
        }
        fun pollOutput(waitUs: Long): Boolean {
            analysisContext.ensureActive()
            if (trace != null) trace.polls++
            val index = decoder.dequeueOutputBuffer(info, waitUs)
            if (trace != null && index == MediaCodec.INFO_TRY_AGAIN_LATER) trace.emptyPolls++
            return if (index < 0) index != MediaCodec.INFO_TRY_AGAIN_LATER else drainOutput(index, info)
        }
        while (!outputDone) {
            if (delivery != null) {
                when (val event = delivery.receive()) {
                    is CloudCallbackDelivery.Input -> {
                        if (inputDone) continue
                        if (trace != null) trace.inputEvents++
                        feedInput(event.index)
                    }
                    is CloudCallbackDelivery.Output -> {
                        if (trace != null) trace.outputEvents++
                        drainOutput(event.index, event.info)
                    }
                }
            } else if (batchBuffers) {
                var progressed = false
                while (!outputDone && pollOutput(0L)) progressed = true
                while (!outputDone && !inputDone && pollInput(0L)) progressed = true
                if (!progressed && !outputDone) pollOutput(1_000L)
            } else {
                if (!inputDone) pollInput(10_000L)
                pollOutput(10_000L)
            }
        }
        sampler.finish()""")
    return source + "\n\n" + types


def prepare_complete_quick(decoder, image_reader=False, platform_workers=False, stage_profile=False, callbacks=False):
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise ValueError("Complete Quick tests run only in the disposable GitHub runner")
    project = Path(os.environ["GITHUB_WORKSPACE"]).resolve() / "greater-art-source/greater-art"
    package = "com/local/listentomusic/playback"
    if decoder.resolve() != project / f"app/src/main/java/{package}/StackPictureAlign.kt":
        raise ValueError("Expected the staged decoder source only")
    test = project / f"app/src/androidTest/java/{package}/CloudPictureProbeTest.kt"
    kit = Path(__file__).with_name("CloudPictureProbeTest.kt").read_text(encoding="utf-8")
    def payload(label):
        start, end = f"/* GA_{label}_BEGIN\n", f"\nGA_{label}_END */"
        if kit.count(start) != 1 or kit.count(end) != 1:
            raise ValueError(f"Missing or duplicate {label}")
        return kit.split(start, 1)[1].split(end, 1)[0]

    if callbacks:
        label = "QUICK_CALLBACK_TEST"
    elif stage_profile:
        label = "QUICK_STAGE_TEST"
    elif image_reader:
        label = "IMAGE_SURFACE_TEST"
    elif platform_workers:
        label = "PLATFORM_WORKERS_TEST"
    else:
        label = "COMPLETE_QUICK_TEST"
    body = payload(label)
    tests = test.read_text(encoding="utf-8")
    anchor = "    @Test fun quickWorkerProbe"
    if tests.count(anchor) != 1 or any(name in tests for name in (
        "fun completeQuickRouteProbe", "fun imageSurfaceProbe", "fun platformQuickWorkersProbe",
        "fun stagesOfUnchangedQuick", "fun callbackDecoderProbe",
    )):
        raise ValueError("Unexpected staged test source")
    source = decoder.read_text(encoding="utf-8")
    if callbacks:
        overlaid = quick_callback_source(source, payload("QUICK_CALLBACK_TYPES"))
    elif stage_profile:
        overlaid = quick_stage_source(source, payload("QUICK_STAGE_TYPES"))
    else:
        overlaid = {
            "IMAGE_SURFACE_TEST": image_surface_source,
            "PLATFORM_WORKERS_TEST": platform_worker_source,
            "COMPLETE_QUICK_TEST": complete_quick_source,
        }[label](source)
    decoder.write_text(overlaid, encoding="utf-8")
    test.write_text(tests.replace(anchor, body.rstrip() + "\n\n" + anchor, 1), encoding="utf-8")


def verify_quick_stage_profile(log):
    # These elapsed phases are exclusive on the calling thread. Codec work
    # can also run asynchronously inside the platform or in another process.
    stages = (
        "IO_DISPATCH", "MUTEX", "SOURCE_OPEN", "CODEC_CREATE", "CODEC_START", "CODEC_RELEASE",
        "FLUSH", "SEEK", "IDR", "INPUT_STATUS", "INPUT_EMPTY", "OUTPUT_STATUS", "OUTPUT_EMPTY",
        "GET_INPUT", "EXTRACT_READ", "EXTRACT_ADVANCE", "QUEUE", "GET_IMAGE", "FRAME_SAMPLE",
        "RELEASE_OUTPUT", "SCORE",
    )
    rows = {"QUICK_PROFILE_BEGIN": [], "QUICK_PROFILE_TAKE": [], "QUICK_PROFILE_RECEIPT": []}
    for line in log.read_text(encoding="utf-8").splitlines():
        tag, _, fields = line.partition(" ")
        if tag in rows:
            rows[tag].append(dict(field.split("=", 1) for field in fields.split()))
    starts = rows["QUICK_PROFILE_BEGIN"]
    receipts = rows["QUICK_PROFILE_RECEIPT"]
    takes = rows["QUICK_PROFILE_TAKE"]
    if ([r["mode"] for r in receipts] != ["control", "hd"] or
            [(r["mode"], r["pid"]) for r in starts] != [(r["mode"], r["pid"]) for r in receipts] or
            len({r["pid"] for r in receipts}) != 2 or
            any(t["pid"] not in {r["pid"] for r in receipts} for t in takes)):
        raise ValueError("Expected separate cold control and 1080p profiles with complete receipts")
    for row in receipts:
        hd = row["mode"] == "hd"
        expected = [500_000, 250_000, None, 1_000_000, 1_500_000] if hd else [500_000, None]
        failures = row["failures"].split(",")
        offsets = row["offsetsUs"].split(",")
        progress = [] if row["progress"] == "-" else [int(i) for i in row["progress"].split(",")]
        recorded = [t for t in takes if t["pid"] == row["pid"]]
        timed_out = row["timeout"] == "true"
        elapsed = int(row["analysisNs"])
        if (row["timeout"] not in {"true", "false"} or elapsed <= 0 or
                len(failures) != len(expected) + 1 or len(offsets) != len(expected) or
                not 1 <= len(recorded) <= len(failures) or
                [int(t["take"]) for t in recorded] != list(range(len(recorded))) or
                progress != list(range(len(progress))) or len(progress) > len(recorded)):
            raise ValueError("Invalid Quick progress or missing per-take profile")
        if timed_out:
            if (not hd or elapsed < 44_900_000_000 or "QUICK_TIME_LIMIT" not in failures or
                    any(f not in {"-", "QUICK_TIME_LIMIT"} for f in failures) or
                    any(f != "QUICK_TIME_LIMIT" for f in failures[len(recorded):])):
                raise ValueError("Expected an actual Quick deadline, not a decoder failure")
        elif any(f != "-" for f in failures) or len(progress) != len(failures):
            raise ValueError("A finished Quick profile must evaluate the entire fixture set")

        total_wall = {stage: 0 for stage in stages}
        total_cpu = dict(total_wall)
        read_ns = 0
        for i, receipt in enumerate(recorded):
            values = [int(receipt[key]) for key in
                      ("scored", "retained", "samplesObserved", "inWindow", "decoded", "packets")]
            if values[0] < 0 or values != sorted(values) or int(receipt["acquireNs"]) <= 0:
                raise ValueError("Inconsistent packet, output, sample or matcher counts")
            ready = receipt["status"] == "READY"
            score_done = receipt["scoreDone"] == "true"
            if (receipt["scoreDone"] not in {"true", "false"} or
                    not 0 <= int(receipt["windowsDone"]) <= int(receipt["windowAttempts"]) or
                    (not ready and (receipt["status"] != "CANCELLED" or i != len(recorded) - 1 or
                                    failures[i] != "QUICK_TIME_LIMIT" or values[1] != 0)) or
                    (ready and (values[1] <= 0 or int(receipt["windowsDone"]) != (3 if hd or i == 0 else 1))) or
                    (values[-2] > 0 and receipt["codec"] == "-") or
                    (i in progress and not (ready and score_done and values[0] == values[1]))):
                raise ValueError("Decode or scoring receipts disagree with the production result")
            per_take_read = 0
            for stage in stages:
                wall, cpu, calls = (int(n) for n in receipt[stage].split(","))
                if (wall < 0 or calls < 0 or cpu < -1 or cpu > wall or (calls == 0 and (wall != 0 or cpu != 0))
                        or (stage == "SCORE" and calls != int(values[0] > 0))):
                    raise ValueError(f"Invalid phase measurement: {stage}")
                if stage != "SCORE":
                    per_take_read += wall
                total_wall[stage] += wall
                total_cpu[stage] = -1 if cpu < 0 or total_cpu[stage] < 0 else total_cpu[stage] + cpu
            acquire = int(receipt["acquireNs"])
            if per_take_read > acquire:
                raise ValueError("Stage timings overlap or lie outside the bounded read")
            read_ns += acquire

        if read_ns + total_wall["SCORE"] > elapsed:
            raise ValueError("Read and scoring exceed the estimated wall time")
        for i, (observed, target) in enumerate(zip(offsets, expected, strict=True), start=1):
            if failures[i] == "QUICK_TIME_LIMIT":
                if observed != "null":
                    raise ValueError("A timed-out track must not be treated as a completed proposal")
            elif target is None:
                if observed != "null":
                    raise ValueError("The unrelated video must not match")
            elif observed == "null" or not abs(float(observed) - target) <= 2_000:
                raise ValueError(f"Known offset did not survive the observational overlay: {row['mode']} track {i}")
        if hd:
            if row["playback"] != "1920x1080":
                raise ValueError("Missing full native playback load")
            validate_playback(row)
            print_playback([row], "quick-stage-profile")
        elif row["playback"] != "off":
            raise ValueError("Unexpected calibration load")
        if not all(total_wall[s] > 0 for s in ("QUEUE", "GET_IMAGE", "FRAME_SAMPLE", "SCORE")):
            raise ValueError("Profile is missing decoded pictures or timing for the expected path")
        accounted = sum(total_wall.values())
        print(f"QUICK_PROFILE_VALID mode={row['mode']} timeout={row['timeout']} elapsedNs={elapsed} "
              f"readNs={read_ns} unassignedNs={elapsed - accounted} "
              f"packets={sum(int(t['packets']) for t in recorded)} "
              f"decoded={sum(int(t['decoded']) for t in recorded)} "
              f"scored={sum(int(t['scored']) for t in recorded)}")
        for stage in sorted(stages, key=total_wall.get, reverse=True):
            print(f"QUICK_PROFILE_PHASE mode={row['mode']} name={stage} wallNs={total_wall[stage]} "
                  f"callerCpuNs={total_cpu[stage]} sharePct={100 * total_wall[stage] / elapsed:.3f}")


def compare_complete_quick(log, pairs, platform_workers=False):
    rows = bench_rows(log)
    axis = "workers" if platform_workers else "route"
    choices = ("1", "2") if platform_workers else ("local", "platform")
    expected_order = [(pair, arm) for pair in range(1, pairs + 1)
                      for arm in (choices if pair % 2 else choices[::-1])]
    if ([(int(row["pair"]), row[axis]) for row in rows] != expected_order
            or len({row["pid"] for row in rows}) != len(rows)):
        raise ValueError("Missing, repeated or non-alternating process-cold Quick trials")
    qualified = True
    for row in rows:
        expected_codec = {"local": "c2.android.avc.decoder", "platform": "c2.goldfish.h264.decoder"}
        offsets = row["offsetsUs"].split(",")
        nominal = [500_000, 250_000, None, 1_000_000, 1_500_000]
        matches = len(offsets) == len(nominal) and all(
            observed == "null" if target is None else observed != "null" and abs(float(observed) - target) <= 2_000
            for observed, target in zip(offsets, nominal, strict=True)
        )
        retained = [0 if count == "-" else int(count) for count in row["retained"].split(",")]
        hashes = row["evidence"].split(",")
        validate_playback(row)
        if platform_workers:
            # Sum of overlapping read durations is not a wall-time component.
            times_valid = (0 < int(row["referenceMs"]) <= int(row["analysisMs"])
                           and int(row["readMs"]) >= int(row["referenceMs"]))
            mode_valid = (row["peak"] == row["workers"] and row["remaining"] == "0"
                          and row["codec"] == expected_codec["platform"] and row["failures"] == "-,-,-,-,-,-")
        else:
            times_valid = (int(row["readMs"]) > 0 and int(row["nonReadMs"]) >= 0
                           and int(row["readMs"]) + int(row["nonReadMs"]) == int(row["analysisMs"]))
            mode_valid = row["codec"] == expected_codec[row["route"]] and row["failures"] == "-"
        complete = (row["progress"] == "0,1,2,3,4,5" and row["readAttempts"] == "6"
                    and row["timeout"] == "false" and row["source"] == "1920x1080"
                    and row["separate"] == "6" and row["fallbacks"] == "0"
                    and times_valid and mode_valid
                    and matches and len(retained) == 6 and all(count > 0 for count in retained)
                    and len(hashes) == 6 and all(re.fullmatch(r"[a-f0-9]{64}", digest) for digest in hashes)
                    and int(row["rawOutputs"]) >= sum(retained)
                    and 0 < int(row["analysisMs"]) <= 45_000)
        overlap = f" peak={row['peak']} remaining={row['remaining']}" if platform_workers else ""
        print(f"QUICK_FULL_TRIAL pair={row['pair']} {axis}={row[axis]} qualified={complete}{overlap} "
              f"analysisMs={row['analysisMs']} progress={row['progress']} timeout={row['timeout']} "
              f"failures={row['failures']} codec={row['codec']} offsetsUs={row['offsetsUs']} "
              f"rawOutputs={row['rawOutputs']} retained={row['retained']}")
        qualified &= complete
    if not qualified:
        raise ValueError("A full six-clip Quick arm did not qualify; no speedup can be inferred")
    parity_fields = ("evidence", "retained", "offsetsUs") + (("rawOutputs",) if platform_workers else ())
    if any(any(row[key] != rows[0][key] for key in parity_fields) for row in rows[1:]):
        raise ValueError("Decoder routes or trials did not retain identical picture evidence and offsets")
    print(f"QUICK_FULL_IDENTICAL_EVIDENCE_PAIRS={pairs}")
    if pairs == 5:
        medians = {}
        for name in choices:
            arm = [row for row in rows if row[axis] == name]
            times = [int(row["analysisMs"]) for row in arm]
            medians[name] = median(times)
            print(f"QUICK_FULL_TIMING {axis}={name} medianMs={medians[name]} slowestMs={max(times)}")
            print_playback(arm, f"quick-full-{name}")
        gain = 100 * (1 - medians[choices[1]] / medians[choices[0]])
        print(f"QUICK_FULL_REDUCTION_PCT={gain:.2f} target20={'MET' if gain >= 20 else 'NOT_MET'}")


def steady_surface_playback(row, phase):
    ms, position, rendered, dropped, gaps, buffer, missing = (
        int(row[phase + key]) for key in ("Ms", "Position", "Rendered", "Dropped", "Gaps", "Buffer", "Missing")
    )
    return (ms > 0 and ms * 9 <= position * 10 <= ms * 11 and rendered * 1_000 >= ms * 22
            and 0 <= dropped * 20 <= rendered + dropped and gaps == buffer == missing == 0)


def compare_image_surface(log, case, pairs):
    lines = log.read_text(encoding="utf-8").splitlines()
    rows = [dict(item.split("=", 1) for item in line.split())
            for line in lines if line.startswith(f"surfaceCase={case} ")]
    order = [(str(pair), output) for pair in range(1, pairs + 1)
             for output in (("reader", "buffer") if case == "matched" and pair == 1 else ("buffer", "reader"))]
    if ([(row["pair"], row["output"]) for row in rows] != order
            or len({row["pid"] for row in rows}) != len(rows)):
        if any(line.startswith(f"IMAGE_SURFACE_PRECHECK_BLOCKED case={case} ") for line in lines):
            raise ValueError("Playback did not settle before a scan; no comparable timing pair")
        raise ValueError("Missing fresh-process and counterbalanced ImageReader observations")
    qualified = True
    for row in rows:
        validate_playback(row)
        ready = (1 <= int(row["idleWindow"]) <= 3 and 1_900 <= int(row["idleMs"]) <= 2_800
                 and steady_surface_playback(row, "idle"))
        offset = row["matchedUs"]
        matches = offset == "null" if case == "conflicting" else offset != "null" and abs(float(offset) - 500_000) <= 2_000
        hashes = row["evidence"].split(",")
        complete = (ready and row["timeout"] == "false" and row["failures"] == "-" and row["progress"] == "0,1"
                    and row["codec"] == "c2.goldfish.h264.decoder" and row["retained"] == "576,864"
                    and row["separate"] == "2" and row["fallbacks"] == "0" and row["source"] == "1920x1080"
                    and int(row["rawOutputs"]) >= int(row["inWindow"]) >= 1_440
                    and 0 < int(row["readMs"]) <= int(row["analysisMs"]) <= 45_000
                    and matches and len(hashes) == 2
                    and all(re.fullmatch(r"[a-f0-9]{64}", digest) for digest in [row["pts"], *hashes]))
        print(f"IMAGE_SURFACE_TRIAL case={case} pair={row['pair']} output={row['output']} qualified={complete} "
              f"elapsedMs={row['analysisMs']} offsetUs={offset} progress={row['progress']} failures={row['failures']} "
              f"inWindow={row['inWindow']} retained={row['retained']} timeout={row['timeout']}")
        qualified &= complete
    if not qualified:
        raise ValueError("The offscreen A/B did not complete both arms with unchanged accuracy")
    if any(rows[0][key] != rows[1][key] for key in ("inWindow", "pts", "evidence", "matchedUs")):
        raise ValueError("ImageReader changed decoder timestamps, scored evidence, or the offset")
    for pair in range(1, pairs + 1):
        pair_rows = {row["output"]: row for row in rows if row["pair"] == str(pair)}
        playback = all(steady_surface_playback(row, "scan") for row in pair_rows.values())
        for output, row in pair_rows.items():
            print_playback([row], f"image-surface-{case}-{pair}-{output}")
        print(f"IMAGE_SURFACE_PARITY=PASS case={case} pair={pair} bufferMs={pair_rows['buffer']['analysisMs']} "
              f"readerMs={pair_rows['reader']['analysisMs']} steadyPlayback={playback}")


def compare_quick_callbacks(log, pairs, route="local"):
    lines = log.read_text(encoding="utf-8").splitlines()
    rows = [dict(item.split("=", 1) for item in line.split()[1:])
            for line in lines if line.startswith("CALLBACK_TRIAL ")]
    expected_order = [("1", "poll"), ("1", "callback"), ("2", "callback"), ("2", "poll")][:pairs * 2]
    if ([(row["pair"], row["arm"]) for row in rows] != expected_order or
            len({row["pid"] for row in rows}) != len(rows) or
            any(row.get("route", "local") != route for row in rows)):
        if any(line.startswith("CALLBACK_PRECHECK_BLOCKED ") for line in lines):
            raise ValueError("Native playback did not reach the fixed pre-scan load; no timing comparison")
        raise ValueError("Missing callback observations in separate, counterbalanced processes")

    expected_codec = {"local": "c2.android.avc.decoder", "platform": "c2.goldfish.h264.decoder"}[route]
    for row in rows:
        # Older local logs counted only empty polls. On the platform codec a
        # synchronous dequeue may succeed each time, so count every poll now.
        polls = int(row["pollCalls"] if route == "platform" else row.get("pollCalls", row["emptyPolls"]))
        empty = int(row["emptyPolls"])
        print(f"QUICK_CALLBACK_OBSERVED pair={row['pair']} arm={row['arm']} status={row['status']} "
              f"elapsedNs={row['elapsedNs']} packets={row['packets']} decoded={row['decoded']} "
              f"inWindow={row['inWindow']} eos={row['eos']} emptyPolls={row['emptyPolls']} "
              f"inputEvents={row['inputEvents']} outputEvents={row['outputEvents']}")
        validate_playback(row)
        print_playback([row], f"callback-{row['pair']}-{row['arm']}")
        elapsed = int(row["elapsedNs"])
        if (row["status"] != "ready" or not 0 < elapsed <= 45_000_000_000 or
                row["source"] != "1920x1080" or row["codec"] != expected_codec or not 0 <= empty <= polls or
                row["windows"] != "8000000:16000000,32000000:40000000,56000000:64000000" or
                row["fallbacks"] != "0" or row["eos"] != "3" or row["windowAttempts"] != "3" or
                row["packets"] != "594" or row["decoded"] != "594" or
                row["inWindow"] != "576" or row["retained"] != "576" or int(row["anchors"]) < 12 or
                not 1_900 <= int(row["idleMs"]) <= 2_800 or not steady_surface_playback(row, "idle") or
                not all(re.fullmatch(r"[a-f0-9]{64}", row[k]) for k in ("packetHash", "rawHash", "evidence"))):
            raise ValueError("Probe did not complete all three reference windows with the same decoder and active load")
        if row["arm"] == "callback":
            if polls != 0 or int(row["inputEvents"]) != 597 or not 594 <= int(row["outputEvents"]) <= 597:
                raise ValueError("Callback arm did not receive all buffer events without polling")
        elif polls <= 0 or row["inputEvents"] != "0" or row["outputEvents"] != "0":
            raise ValueError("Polling arm did not use the original synchronous delivery")
    if any(any(row[k] != rows[0][k] for k in ("packetHash", "rawHash", "evidence", "anchors")) for row in rows[1:]):
        raise ValueError("Callback decoder changed the packet sequence, raw pictures or matcher inputs")

    advance = True
    for pair in range(1, pairs + 1):
        arms = {row["arm"]: row for row in rows if row["pair"] == str(pair)}
        baseline, candidate = arms["poll"], arms["callback"]
        poll_ns, callback_ns = int(baseline["elapsedNs"]), int(candidate["elapsedNs"])
        # This is a screening model for the same 5,004-packet synthetic workload,
        # not a conclusion about its full six-clip speed or real phone performance.
        projected = callback_ns * 5_004 / 594
        playing = all(steady_surface_playback(row, "scan") for row in arms.values())
        stable = all(
            int(candidate["scan" + missed]) * int(baseline["scan" + count])
            <= int(baseline["scan" + missed]) * int(candidate["scan" + count])
            for missed, count in (("Dropped", "Rendered"), ("Missed", "Ui"))
        )
        qualifies = projected <= 45_000_000_000 and callback_ns * 5 <= poll_ns * 4 and playing and stable
        advance = advance and qualifies
        print(f"QUICK_CALLBACK_PARITY pair={pair} pollNs={poll_ns} callbackNs={callback_ns} "
              f"referenceChangePct={100 * (poll_ns - callback_ns) / poll_ns:.3f} "
              f"linearFullProjectionNs={int(projected)} playing={str(playing).lower()} "
              f"counterNonRegressed={str(stable).lower()}")
    print(f"QUICK_CALLBACK_SCREEN pairs={pairs} advance={str(advance).lower()}")


DIRECT_AVC_SOURCE = r"""
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#ifdef GA_DIRECT_AVC_LOW_CPU
#include <sys/resource.h>
#endif
#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/intreadwrite.h>

/* Synthetic MP4 only. No rendering, frame skipping, or analysis resizing. */
struct timings { int64_t seek, read, decode, sample; };
static const AVRational micros = {1, 1000000};

static int64_t now_ns(void) {
    struct timespec clock;
    if (clock_gettime(CLOCK_MONOTONIC, &clock) != 0) abort();
    return (int64_t)clock.tv_sec * 1000000000 + clock.tv_nsec;
}

static int tagged_time(char tag, int64_t value) {
    uint8_t out[9] = {(uint8_t)tag};
    AV_WB64(out + 1, (uint64_t)value);
    return fwrite(out, 1, sizeof(out), stdout) == sizeof(out) ? 0 : -1;
}

static int64_t micros_floor(int64_t pts, AVRational time_base) {
    return av_rescale_q_rnd(pts, time_base, micros, AV_ROUND_DOWN);
}

static int drain(AVCodecContext *codec, AVFrame *frame, AVRational time_base,
                 int width, int height, int64_t start, int64_t end, int eos, struct timings *timing) {
    for (;;) {
        int64_t begin = now_ns();
        int status = avcodec_receive_frame(codec, frame);
        timing->decode += now_ns() - begin;
        if (status == AVERROR(EAGAIN)) return eos ? -1 : 0;
        if (status == AVERROR_EOF) return eos ? 0 : -1;
        if (status < 0 || frame->pts == AV_NOPTS_VALUE || frame->width != width ||
            frame->height != height || frame->format != AV_PIX_FMT_YUV420P ||
            !frame->data[0] || frame->linesize[0] < width || frame->decode_error_flags) return -1;
        int64_t pts = micros_floor(frame->pts, time_base);
        if (tagged_time('D', pts) < 0) return -1;
        if (pts >= start && pts < end) {
            begin = now_ns();
            uint8_t y[256];
            for (int row = 0; row < 16; row++) {
                int py = (2 * row + 1) * height / 32;
                for (int col = 0; col < 16; col++) {
                    int px = (2 * col + 1) * width / 32;
                    y[16 * row + col] = frame->data[0][py * frame->linesize[0] + px];
                }
            }
            if (tagged_time('F', pts) < 0 || fwrite(y, 1, sizeof(y), stdout) != sizeof(y)) return -1;
            timing->sample += now_ns() - begin;
        }
    }
}

static int send(AVCodecContext *codec, const AVPacket *pkt, struct timings *timing) {
    int64_t begin = now_ns();
    int status = avcodec_send_packet(codec, pkt);
    timing->decode += now_ns() - begin;
    return status;
}

int main(int argc, char **argv) {
    AVFormatContext *input = NULL;
    AVCodecContext *codec = NULL;
    AVFrame *frame = NULL;
    AVPacket *packet = NULL;
    struct timings timing = {0};
    int status = 1;
    av_log_set_level(AV_LOG_ERROR);
    if (argc < 6 || argc > 12 || (argc - 4) % 2 != 0) return 2;
    int decode_threads = 2;
#ifdef GA_DIRECT_AVC_LOW_CPU
    // Yield CPU to playback, without dropping or resizing analysis frames.
    if (setpriority(PRIO_PROCESS, 0, 5) != 0 || getpriority(PRIO_PROCESS, 0) != 5) {
        fputs("could not set the analysis priority\n", stderr);
        return 2;
    }
    decode_threads = 1;
#endif
    int width = atoi(argv[2]), height = atoi(argv[3]);
    if (!((width == 1920 && height == 1080) || (width == 320 && height == 192))) return 2;
    const AVInputFormat *mov = av_find_input_format("mov");
    if (!mov || avformat_open_input(&input, argv[1], mov, NULL) < 0 ||
        avformat_find_stream_info(input, NULL) < 0) goto cleanup;
    int track = av_find_best_stream(input, AVMEDIA_TYPE_VIDEO, -1, -1, NULL, 0);
    if (track < 0) goto cleanup;
    const AVStream *stream = input->streams[track];
    const AVCodecParameters *params = stream->codecpar;
    if (params->codec_id != AV_CODEC_ID_H264 || params->width != width || params->height != height) goto cleanup;
    const AVCodec *h264 = avcodec_find_decoder(AV_CODEC_ID_H264);
    if (!h264) goto cleanup;
    codec = avcodec_alloc_context3(h264);
    frame = av_frame_alloc();
    packet = av_packet_alloc();
    if (!codec || !frame || !packet || avcodec_parameters_to_context(codec, params) < 0) goto cleanup;
    codec->pkt_timebase = stream->time_base;
    codec->thread_count = decode_threads;
    codec->thread_type = FF_THREAD_FRAME | FF_THREAD_SLICE;
    codec->err_recognition = AV_EF_EXPLODE;
    if (avcodec_open2(codec, h264, NULL) < 0 || codec->thread_count != decode_threads) goto cleanup;
    for (int arg = 4; arg < argc; arg += 2) {
        int64_t start = strtoll(argv[arg], NULL, 10), end = strtoll(argv[arg + 1], NULL, 10);
        if (start < 0 || end <= start || end > 210000000) goto cleanup;
        int64_t begin = now_ns();
        if (av_seek_frame(input, track, av_rescale_q(start, micros, stream->time_base), AVSEEK_FLAG_BACKWARD) < 0) goto cleanup;
        avcodec_flush_buffers(codec);
        timing.seek += now_ns() - begin;
        if (tagged_time('W', (arg - 4) / 2) < 0) goto cleanup;
        for (;;) {
            begin = now_ns();
            int read = av_read_frame(input, packet);
            timing.read += now_ns() - begin;
            if (read == AVERROR_EOF) break;
            if (read < 0) goto cleanup;
            if (packet->stream_index == track) {
                if (packet->pts == AV_NOPTS_VALUE) goto cleanup;
                int64_t pts = micros_floor(packet->pts, stream->time_base);
                if (pts >= end + 250000) {
                    av_packet_unref(packet);
                    break;
                }
                if (tagged_time('P', pts) < 0 || send(codec, packet, &timing) < 0 ||
                    drain(codec, frame, stream->time_base, width, height, start, end, 0, &timing) < 0) goto cleanup;
            }
            av_packet_unref(packet);
        }
        if (send(codec, NULL, &timing) < 0 ||
            drain(codec, frame, stream->time_base, width, height, start, end, 1, &timing) < 0 ||
            tagged_time('E', (arg - 4) / 2) < 0) goto cleanup;
    }
    if (tagged_time('S', timing.seek) < 0 || tagged_time('R', timing.read) < 0 ||
        tagged_time('C', timing.decode) < 0 || tagged_time('L', timing.sample) < 0 ||
        tagged_time('Z', 0) < 0 || fflush(stdout) != 0) goto cleanup;
    status = 0;
cleanup:
    if (status) fputs("direct AVC probe failed; refuse partial evidence\n", stderr);
    av_packet_free(&packet);
    av_frame_free(&frame);
    avcodec_free_context(&codec);
    avformat_close_input(&input);
    return status;
}
"""


def reuse_avc_source():
    """Keep the frozen packet/window loop; change only the lifetime and request transport."""
    text = DIRECT_AVC_SOURCE
    def change(old, new):
        nonlocal text
        if text.count(old) != 1: raise ValueError("Unexpected frozen reader: " + old[:75])
        text = text.replace(old, new, 1)
    change("#include <stdint.h>", "#include <stdint.h>\n#include <inttypes.h>")
    change("static const AVRational micros", "static FILE *reply;\nstatic const AVRational micros")
    # Keep the exact binary receipt on disk and the original Java parser (including EOF).
    change("sizeof(out), stdout)", "sizeof(out), reply)")
    change("sizeof(y), stdout)", "sizeof(y), reply)")
    change("    struct timings timing = {0};\n", "")
    change("if (argc < 6 || argc > 12 || (argc - 4) % 2 != 0)", "if (argc != 5)")
    change("    for (int arg = 4; arg < argc; arg += 2) {\n"
           "        int64_t start = strtoll(argv[arg], NULL, 10), end = strtoll(argv[arg + 1], NULL, 10);",
           """    for (;;) {
        int count = 0;
        int command = scanf("%d", &count);
        if (command == EOF && feof(stdin)) { status = 0; break; }
        if (command != 1 || count < 1 || count > 4) goto cleanup;
        struct timings timing = {0};
        reply = fopen(argv[4], "wb");
        if (!reply) goto cleanup;
        for (int number = 0; number < count; number++) {
        int64_t start, end;
        if (scanf("%" SCNd64 " %" SCNd64, &start, &end) != 2) goto cleanup;""")
    if text.count("(arg - 4) / 2") != 2: raise ValueError("Window receipt tags changed")
    text = text.replace("(arg - 4) / 2", "number")
    change("tagged_time('Z', 0) < 0 || fflush(stdout) != 0) goto cleanup;\n    status = 0;",
           """tagged_time('Z', 0) < 0) goto cleanup;
        int saved = fclose(reply); reply = NULL;
        if (saved || putchar('K') == EOF || fflush(stdout)) goto cleanup;
    }""")
    change("cleanup:\n", "cleanup:\n    if (reply) fclose(reply);\n")
    start=text.index("        int64_t start, end;"); end=text.index("        int saved = fclose(reply)",start)
    text=text[:start]+"".join("    "+line for line in text[start:end].splitlines(keepends=True))+text[end:]
    return text


def descriptor_avc_source():
    """Change only input/output transport. Keep P57's decoder, windows and samples."""
    source = DIRECT_AVC_SOURCE
    def once(old, new):
        nonlocal source
        if source.count(old) != 1:
            raise ValueError("Descriptor adapter no longer matches the archived reader: " + old)
        source = source.replace(old, new, 1)
    once("static int tagged_time", r"""
#include <jni.h>
#include <errno.h>
#include <string.h>
#include <unistd.h>
#include <sys/stat.h>
#include <libavutil/mem.h>

// One call on one private analysis thread. Never change app stdout or open a path.
struct ga_slice {
    int fd;
    int64_t start, length, pos, deadline, next_check;
    JNIEnv *env;
    jobject cancel;
    jmethodID cancelled;
    int stopped;
    AVIOContext *io;
    uint8_t *output;
    size_t used, capacity;
};
static _Thread_local struct ga_slice *active;
static int stop_requested(void *opaque) {
    struct ga_slice *s = opaque;
    int64_t t = now_ns();
    if (t >= s->deadline) s->stopped = 1;
    if (!s->stopped && t >= s->next_check) {
        s->next_check = t + 8000000;
        if ((*s->env)->CallBooleanMethod(s->env, s->cancel, s->cancelled) ||
            (*s->env)->ExceptionCheck(s->env)) s->stopped = 1;
    }
    return s->stopped;
}
static int slice_read(void *opaque, uint8_t *dst, int count) {
    struct ga_slice *s = opaque;
    if (stop_requested(s)) return AVERROR_EXIT;
    int64_t left = s->length - s->pos;
    if (!left) return AVERROR_EOF;
    ssize_t n;
    do { n = pread(s->fd, dst, left < count ? (size_t)left : (size_t)count, s->start + s->pos); }
    while (n < 0 && errno == EINTR && !stop_requested(s));
    if (n <= 0) return n == 0 ? AVERROR_EOF : AVERROR(errno);
    s->pos += n;
    return (int)n;
}
static int64_t slice_seek(void *opaque, int64_t offset, int whence) {
    struct ga_slice *s = opaque;
    if (stop_requested(s)) return AVERROR_EXIT;
    whence &= ~AVSEEK_FORCE;
    if (whence == AVSEEK_SIZE) return s->length;
    int64_t base = whence == SEEK_SET ? 0 : whence == SEEK_CUR ? s->pos :
                   whence == SEEK_END ? s->length : -1;
    if (base < 0 || offset < -base || offset > s->length - base) return AVERROR(EINVAL);
    return s->pos = base + offset;
}
static int slice_open(AVFormatContext **input, const AVInputFormat *format) {
    struct ga_slice *s = active;
    *input = avformat_alloc_context();
    if (!*input) return AVERROR(ENOMEM);
    unsigned char *buf = av_malloc(32768);
    if (!buf) return AVERROR(ENOMEM);
    s->io = avio_alloc_context(buf, 32768, 0, s, slice_read, NULL, slice_seek);
    if (!s->io) { av_free(buf); return AVERROR(ENOMEM); }
    (*input)->pb = s->io;
    (*input)->flags |= AVFMT_FLAG_CUSTOM_IO;
    (*input)->interrupt_callback = (AVIOInterruptCB){stop_requested, s};
    // MP4 data references must stay inside the supplied descriptor.
    AVDictionary *options = NULL;
    av_dict_set(&options, "enable_drefs", "0", 0);
    int rc = avformat_open_input(input, NULL, format, &options);
    av_dict_free(&options);
    return rc;
}
static size_t write_result(const uint8_t *bytes, size_t count) {
    if (count > active->capacity - active->used) return 0;
    memcpy(active->output + active->used, bytes, count);
    active->used += count;
    return count;
}
static int tagged_time""")
    once("fwrite(out, 1, sizeof(out), stdout)", "write_result(out, sizeof(out))")
    once("fwrite(y, 1, sizeof(y), stdout)", "write_result(y, sizeof(y))")
    once("fflush(stdout) != 0", "stop_requested(active)")
    once("int main(int argc", "static int decode_slice(int argc")
    once("avformat_open_input(&input, argv[1], mov, NULL)", "slice_open(&input, mov)")
    once("int status = avcodec_receive_frame", "if (stop_requested(active)) return -1;\n        int status = avcodec_receive_frame")
    once("int read = av_read_frame", "if (stop_requested(active)) goto cleanup;\n            int read = av_read_frame")
    return source + r"""
JNIEXPORT jbyteArray JNICALL
Java_com_local_listentomusic_playback_CloudUriAvc_readSlice(JNIEnv *env, jobject self,
        jint fd, jlong start, jlong declared, jlongArray times, jlong deadline, jobject cancel) {
    (void)self;
    if (active || fd < 0 || start < 0 || declared < -1 || declared == 0 || !times || !cancel ||
        deadline <= now_ns() || lseek(fd, 0, SEEK_CUR) < 0) return NULL;
    jsize n = (*env)->GetArrayLength(env, times);
    if (n < 2 || n > 8 || n % 2) return NULL;
    struct stat st;
    if (fstat(fd, &st) != 0) return NULL;
    if (declared == -1) {
        if (!S_ISREG(st.st_mode) || st.st_size <= start) return NULL;
        declared = st.st_size - start;
    }
    if (declared > INT64_MAX - start ||
        (S_ISREG(st.st_mode) && start + declared > st.st_size)) return NULL;
    jclass cls = (*env)->GetObjectClass(env, cancel);
    if (!cls) return NULL;
    jmethodID method = (*env)->GetMethodID(env, cls, "getAsBoolean", "()Z");
    if (!method) return NULL;
    jlong points[8]; char storage[8][32]; char *argv[12] = {"ga", NULL, "1920", "1080"};
    (*env)->GetLongArrayRegion(env, times, 0, n, points);
    if ((*env)->ExceptionCheck(env)) return NULL;
    for (int i = 0; i < n; i++) {
        if (points[i] < 0 || points[i] > 210000000 || ((i & 1) && points[i] <= points[i-1])) return NULL;
        snprintf(storage[i], sizeof(storage[i]), "%lld", (long long)points[i]);
        argv[4+i] = storage[i];
    }
    struct ga_slice s = {.fd=fd, .start=start, .length=declared, .deadline=deadline,
        .env=env, .cancel=cancel, .cancelled=method, .capacity=2*1024*1024};
    if (stop_requested(&s) || !(s.output = malloc(s.capacity))) return NULL;
    active = &s;
    int rc = decode_slice(4+n, argv);
    active = NULL;
    if (s.io) { av_freep(&s.io->buffer); avio_context_free(&s.io); }
    jbyteArray out = NULL;
    if (!rc && !stop_requested(&s)) {
        out = (*env)->NewByteArray(env, (jsize)s.used);
        if (out) (*env)->SetByteArrayRegion(env, out, 0, (jsize)s.used, (const jbyte*)s.output);
    }
    free(s.output);
    return out;
}
"""


def direct_avc_payload(kit, label):
    start, end = f"/* GA_DIRECT_AVC_{label}_BEGIN\n", f"\nGA_DIRECT_AVC_{label}_END */"
    if kit.count(start) != 1 or kit.count(end) != 1:
        raise ValueError(f"Missing or duplicated direct AVC {label}")
    return kit.split(start, 1)[1].split(end, 1)[0] + "\n"


def direct_avc_android_source(kit, source):
    def splice(start, end, body):
        nonlocal source
        if source.count(start) != 1 or source.count(end) != 1:
            raise ValueError("Unexpected direct AVC Android source anchor")
        begin = source.index(start)
        finish = source.index(end, begin)
        source = source[:begin] + body + source[finish:]

    source = source.replace("class CloudDirectAvcTest", "class CloudDirectAvcAndroidTest")
    source = source.replace("/** Hosted Linux feasibility test, not an Android player test. */",
                            "/** Synthetic Android playback and decode test; not the production Stack. */")
    splice("import java.nio.file.Files", "import java.security.MessageDigest", "")
    splice("import java.util.concurrent.TimeUnit", "import kotlin.math.roundToLong",
           direct_avc_payload(kit, "ANDROID_IMPORTS"))
    splice("    private val root: Path", "    private data class Read(",
           direct_avc_payload(kit, "ANDROID_PLAYBACK") + "\n")
    splice("    private fun read(name: String", "    private fun parse(",
           direct_avc_payload(kit, "ANDROID_READER") + "\n")
    return source.replace('@Test fun allSixUseTheSameEvidenceBudgetAndMatcher',
                          'private fun allSixUseTheSameEvidenceBudgetAndMatcher').replace('println("DIRECT_AVC_', 'emit("DIRECT_AVC_')


def direct_stack_sources(kit, decoder, service, reader):
    def require_replace(source, anchor, replacement):
        if source.count(anchor) != 1:
            raise ValueError("Direct Stack probe must match the pinned app or P38 reader")
        return source.replace(anchor, replacement, 1)

    decoder = require_replace(
        decoder,
        "                        StackPictureReadResult.Ready(decode(file, search, reference, allowLocalAvc))",
        """                        val supplied = if (search == StackPictureSearch.QUICK)
                            CloudDirectStackProbe.read?.invoke(file, reference) else null
                        StackPictureReadResult.Ready(supplied ?: decode(file, search, reference, allowLocalAvc))""",
    )
    decoder += """
// Test-only seam in the disposable debug checkout; null keeps the pinned reader.
internal object CloudDirectStackProbe {
    @Volatile var read: (suspend (MediaFile, List<StackPictureWindow>?) -> StackPictureSamples?)? = null
    @Volatile var primary: androidx.media3.exoplayer.ExoPlayer? = null
    @Volatile var onFrame: (() -> Unit)? = null
    @Volatile var holdStackScrollVideo: Boolean = false
    @Volatile var pathsOnlyReviewControl: Boolean = false
    @Volatile var reviewApplyObserver: ((() -> Unit) -> Unit)? = null
}
"""
    service = require_replace(service, '        player.installVideoDiagnostics("PRIMARY")',
                              '        player.installVideoDiagnostics("PRIMARY")\n        CloudDirectStackProbe.primary = player')
    service = require_replace(
        service, "        player.setVideoFrameMetadataListener(com.local.listentomusic.ambient.FrameAmbientPlayback)",
        """        player.setVideoFrameMetadataListener { ptsUs, releaseNs, format, mediaFormat ->
            com.local.listentomusic.ambient.FrameAmbientPlayback
                .onVideoFrameAboutToBeRendered(ptsUs, releaseNs, format, mediaFormat)
            CloudDirectStackProbe.onFrame?.invoke()
        }""",
    )
    service = require_replace(service, "        mediaSession.release()\n        player.release()",
                              "        mediaSession.release()\n        if (CloudDirectStackProbe.primary === player) CloudDirectStackProbe.primary = null\n        player.release()")
    for declaration in ("data class Read(", "fun read(name: String", "fun selectedHash("):
        reader = require_replace(reader, f"    private {declaration}", f"    internal {declaration}")
    reader = require_replace(reader, "    private val instrumentation = InstrumentationRegistry.getInstrumentation()",
                             "    internal var onStackOutput: (() -> Unit)? = null\n"
                             "    private val instrumentation = InstrumentationRegistry.getInstrumentation()")
    reader = require_replace(reader, "                    outputs++\n",
                             "                    outputs++\n                    onStackOutput?.invoke()\n")
    return decoder, service, reader, direct_avc_payload(kit, "STACK_TEST")


def stage_uri_stack(kit, reader, test):
    def insert(text, anchor, before):
        if text.count(anchor) != 1:
            raise ValueError("Stack URI test no longer matches the pinned flow: " + anchor)
        return text.replace(anchor, before + anchor, 1)
    reader = insert(reader, "    private fun parse(", direct_avc_payload(kit, "URI_READER") + "\n")
    test = insert(test, "    private fun fixture(name: String, durationMs: Long)",
                  direct_avc_payload(kit, "URI_CONTROLS") + "\n")
    test = insert(test, '        val traceStack = args.getString("gaStackTrace")',
                  '        check(fadeUi && args.getString("gaStackUri") == "true" && '
                  '!Environment.isExternalStorageManager() && Process.myUid() == context.applicationInfo.uid)\n')
    old = 'reader.read("hd/${files[index].name}", windows, deadline.get())'
    if test.count(old) != 1:
        raise ValueError("Refusing to stage an unknown or duplicate name-based media route")
    test = test.replace(old, '''val selected = Uri.parse(file.sourcePath)
                            check(selected.scheme == "content" && selected.authority == "media")
                            reader.readUri(context, selected, windows, deadline.get()).also {
                                Log.i(tag, "STACK_URI_SOURCE index=$index scope=app-media packets=${it.packets} frames=${it.raw}")
                            }''')
    test = insert(test, '                    if (scanArm == "decode") saveReplay(replayFile, reads)',
                  '                    descriptorControls(files)\n')
    return reader, test


def stage_uri_review_control(kit, test):
    def once(old, new):
        nonlocal test
        if test.count(old) != 1:
            raise ValueError("Prepared Review control lost an anchor: " + old)
        test = test.replace(old, new, 1)
    once("import androidx.compose.ui.test.assertIsDisplayed", "import androidx.compose.ui.test.isDisplayed\nimport androidx.compose.ui.test.assertIsDisplayed")
    once("                    descriptorControls(files)\n", "")
    anchor = "            val primary = files.first()"
    once(anchor, direct_avc_payload(kit, "URI_PREPARED") + anchor)
    once("reader.readUri(context, selected, windows, deadline.get()).also {",
         """val cached = prepared.getValue(file.sourcePath)
                            check(cached.first == windows)
                            cached.second.copy(nativeNs = 0L, sampleNs = 0L, seekNs = 0L,
                                demuxNs = 0L, decodeNs = 0L, lumaNs = 0L).also {""")
    start = "                    for ((file, value) in companions.zip(expected)) {"
    end = "                    check(offsets() == original && playingAll())"
    if test.count(start) != 1:
        raise ValueError("Missing real Review UI")
    a = test.index(start)
    b = test.index(end, a)
    test = test[:a] + direct_avc_payload(kit, "URI_USER_REVIEW") + test[b:]
    once("                    action.performClick()",
         "                    action.assertIsDisplayed().performTouchInput { click() }")
    once("import androidx.compose.ui.test.isDisplayed",
         "import androidx.compose.ui.test.onAllNodesWithTag\nimport androidx.compose.ui.test.isDisplayed")
    once('                    if (shouldApply) compose.onNodeWithText("Timing applied: $matchedCount/5", substring = true).assertIsDisplayed()',
         direct_avc_payload(kit, "URI_CONFIRMATION").rstrip("\n"))
    return test


def stage_boundary(kit, test, decoder, service, coordinator):
    def once(text, key, new):
        if text.count(key) != 1:
            raise ValueError("Pinned boundary-test anchor changed: " + key)
        return text.replace(key, new, 1)
    # Read-only access to the actual six ExoPlayers. No change to a transport method.
    prop = "    @Volatile var onFrame: (() -> Unit)? = null"
    decoder = once(decoder, prop, prop + "\n    @Volatile var boundaryPlayers: (() -> List<Pair<String, androidx.media3.exoplayer.ExoPlayer>>)? = null")
    key = "        StackPlayback.alignmentsCommand = stackCoordinator::setAlignments"
    service = once(service, key, key + "\n        CloudDirectStackProbe.boundaryPlayers = stackCoordinator::pictureQaPlayers")
    key = "    fun voiceDiagnostics(): String"
    coordinator = once(coordinator, key, """    internal fun pictureQaPlayers(): List<Pair<String, androidx.media3.exoplayer.ExoPlayer>> =
        listOfNotNull(primaryPath?.let { it to main }) + voices.map { it.file.path to it.player }

""" + key)
    a = test.index("                    // Visit labels in reading order.")
    b = test.index("                    if (scanArm == \"decode\") saveReplay(replayFile, reads)", a)
    # This separate gate measures a physical Apply tap at two specified positions;
    # it does not re-grade the already recorded all-row or confirmation tests.
    test = test[:a] + direct_avc_payload(kit, "BOUNDARY") + test[b:]
    return test, decoder, service, coordinator


def stage_cut_bounds_for_stack(kit, decoder, *, with_fades=False):
    # Reuse the exact P53 calculation. Replace only its host deadline callback with Android cancellation.
    body = direct_avc_payload(kit, "CUT_BOUNDS").partition("    @Test fun independentCutIntervals")[0]
    if body.count("deadline: Long") != 1 or body.count("checkDeadline(deadline)") != 1:
        raise ValueError("P53 checkpoint did not match")
    body = body.replace("deadline: Long", "checkpoint: () -> Unit").replace("checkDeadline(deadline)", "checkpoint()")
    original = """                    is StackPictureReadResult.Ready -> estimateStackPictureOffset(anchors, read.samples.frames, search) {
                        analysisContext.ensureActive()
                    }?.let { result[file.path] = it }"""
    replacement = """                    is StackPictureReadResult.Ready -> {
                        val coarse = estimateStackPictureOffset(anchors, read.samples.frames, search) {
                            analysisContext.ensureActive()
                        }
                        if (search == StackPictureSearch.QUICK) {
                            val initial = coarse?.offsetUs?.let { Math.round(it) }
                            val fit = cutBounds(reference.frames, read.samples.frames, reference.windows, initial) {
                                analysisContext.ensureActive()
                            }
                            android.util.Log.i("GA-DirectAvcStack", "STACK_CUT original=$initial us=${fit.us} " +
                                "status=${fit.status} low=${fit.low} high=${fit.high} cuts=${fit.counts.joinToString(",")}")
                            if (coarse != null && fit.us != null) result[file.path] = coarse.copy(
                                offsetMs = Math.round(fit.us / 1000.0), offsetUs = fit.us.toDouble())
                        } else if (coarse != null) result[file.path] = coarse
                    }"""
    if decoder.count(original) != 1 or decoder.count("private fun cutBounds(") != 0:
        raise ValueError("Unexpected pinned scorer call; will not modify the sandbox checkout")
    if with_fades:
        soft, boundary, _ = direct_avc_payload(kit, "SOFT_MATCH").partition("    @Test fun gradualWitnesses")
        if (not boundary or soft.count("deadline: Long") != 1 or soft.count("checkDeadline(deadline)") != 2
                or soft.count("quick.maxShiftUs") != 2 or decoder.count("import java.nio.ByteBuffer\n") != 1):
            raise ValueError("Cannot transplant the tested gradual calculation intact")
        decoder = decoder.replace("import java.nio.ByteBuffer\n", "import java.nio.ByteBuffer\nimport kotlin.math.roundToLong\n")
        body += "\n" + soft.replace("deadline: Long", "checkpoint: () -> Unit").replace(
            "checkDeadline(deadline)", "checkpoint()").replace("quick.maxShiftUs", "StackPictureSearch.QUICK.maxShiftUs")
        before = replacement.index('                            android.util.Log.i(')
        after = replacement.index('                        } else if (coarse')
        replacement = replacement[:before] + """                            val fade = softFit(reference.frames, read.samples.frames, reference.windows, initial, fit) {
                                analysisContext.ensureActive()
                            }
                            android.util.Log.i("GA-DirectAvcStack", "STACK_FADE original=$initial hard=${fit.status} " +
                                "us=${fade.us} reason=${fade.reason} events=${fade.counts.joinToString(",")} holdUs=${fade.holdError} " +
                                "matchNs=${System.nanoTime() - matchStart}")
                            if (coarse != null && fade.us != null) result[file.path] = coarse.copy(
                                offsetMs = Math.round(fade.us / 1000.0), offsetUs = fade.us.toDouble())
""" + replacement[after:]
        replacement = replacement.replace("                        val coarse =", "                        val matchStart = System.nanoTime()\n                        val coarse =", 1)
    return decoder.replace(original, replacement, 1) + "\n" + body.strip("\n") + "\n"


def stack_control_tags(source):
    anchors = {
        "import androidx.compose.ui.platform.LocalContext":
            "import androidx.compose.ui.platform.LocalContext\nimport androidx.compose.ui.platform.testTag",
        '                .inspectElement("STACK_TRACK_LIST",':
            '                .testTag("GA_STACK_QA_TRACKS")\n                .inspectElement("STACK_TRACK_LIST",',
        'modifier = Modifier.inspectElement("STACK_MASTER_TIMELINE",':
            'modifier = Modifier.testTag("GA_STACK_QA_TIMELINE").inspectElement("STACK_MASTER_TIMELINE",',
    }
    for before, after in anchors.items():
        if source.count(before) != 1:
            raise ValueError("The test-only Stack control tags require the pinned UI anchors")
        source = source.replace(before, after, 1)
    return source


def stack_scroll_hold_sources(shell, background):
    def replace(source, before, after):
        if source.count(before) != 1:
            raise ValueError("Stack surface test must match the pinned presentation code")
        return source.replace(before, after, 1)

    shell = replace(
        shell, "                listScrolling = listScrolling,",
        """                listScrolling = listScrolling,
                holdOwnedStackSurface = stackPage && playback.stackCount > 0 &&
                    com.local.listentomusic.playback.CloudDirectStackProbe.holdStackScrollVideo,""",
    )
    background = replace(
        background, "    listScrolling: State<Boolean>? = null,",
        """    listScrolling: State<Boolean>? = null,
    holdOwnedStackSurface: Boolean = false,""",
    )
    background = replace(
        background, "    val liveVideoSurface =\n        tiledStack ||",
        """    // An already-owned primary surface is not a second wallpaper decoder.
    val stackOwnsPrimary = holdOwnedStackSurface && usePrimaryVideoBackground &&
        VideoSurfaceOwner.state.value.owner == "BACKGROUND"
    val liveVideoSurface =
        stackOwnsPrimary ||
            tiledStack ||""",
    )
    return shell, background


def stack_review_apply_source(review):
    def require_replace(source, anchor, replacement):
        if source.count(anchor) != 1:
            raise ValueError("Stack Review observer must match the pinned app")
        return source.replace(anchor, replacement, 1)

    review = require_replace(review, "import androidx.compose.runtime.Composable\n",
                             "import androidx.compose.runtime.Composable\nimport androidx.compose.runtime.SideEffect\n")
    review = require_replace(review, "import com.local.listentomusic.playback.StackAlignmentMethod\n",
                             "import com.local.listentomusic.playback.CloudDirectStackProbe\n"
                             "import com.local.listentomusic.playback.StackAlignmentMethod\n")
    return require_replace(
        review,
        "                if (alignment.proposal.isNotEmpty()) {\n                    Button(onClick = onApply,",
        """                if (alignment.proposal.isNotEmpty()) {
                    CloudDirectStackProbe.reviewApplyObserver?.let { observe ->
                        SideEffect { observe(onApply) }
                    }
                    Button(onClick = onApply,""",
    )


DIRECT_STACK_FIXTURES = {
    "reference.mp4": 1728, "shift-500ms.mp4": 1740, "shift-250ms.mp4": 1734,
    "unrelated.mp4": 1728, "shift-1000ms.mp4": 1752, "shift-1500ms.mp4": 1764,
}


def prepare_direct_avc(scratch, android=False, stack=False):
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise ValueError("The direct AVC probe is for the disposable hosted runner")
    if not scratch.resolve().is_relative_to(Path(os.environ["RUNNER_TEMP"]).resolve()):
        raise ValueError("Direct AVC staging must use task-owned runner scratch")
    project = Path(os.environ["GITHUB_WORKSPACE"]).resolve() / "greater-art-source/greater-art"
    tree = "androidTest" if android else "test"
    tests = project / f"app/src/{tree}/java/com/local/listentomusic/playback"
    kit = Path(__file__).with_name("CloudPictureProbeTest.kt").read_text(encoding="utf-8")
    source = direct_avc_payload(kit, "JVM")
    mode = os.environ.get("GA_PROBE_MODE")
    if mode == "direct-avc-stack-edge-observer":
        mode = "direct-avc-stack-boundary"  # Identical candidate app and input videos.
    if not android and mode in ("direct-avc-cadence", "direct-avc-cut-bounds"):
        marker = "    private fun checkDeadline(deadline: Long)"
        if source.count(marker) != 1:
            raise ValueError("Cannot install the isolated cadence test in this reader revision")
        label = "CADENCE" if mode == "direct-avc-cadence" else "CUT_BOUNDS"
        source = source.replace(marker, direct_avc_payload(kit, label) + "\n" + marker)
    if not android and mode in ("direct-avc-edit-mix", "direct-avc-soft-match"):
        marker = "    private fun checkDeadline(deadline: Long)"
        bounds, division, _ = direct_avc_payload(kit, "CUT_BOUNDS").partition(
            "    @Test fun independentCutIntervalsRefineOnlyAcceptedPictures()")
        if not division or source.count(marker) != 1:
            raise ValueError("The frozen cut estimator cannot be staged without modification")
        probe = "SOFT_MATCH" if mode == "direct-avc-soft-match" else "EDIT_MIX"
        source = source.replace(marker, bounds + direct_avc_payload(kit, probe) + "\n" + marker)
    if android:
        source = direct_avc_android_source(kit, source)
    if stack:
        decoder = project / "app/src/main/java/com/local/listentomusic/playback/StackPictureAlign.kt"
        service = decoder.with_name("PlaybackService.kt")
        decoder_source, service_source, source, test = direct_stack_sources(
            kit, decoder.read_text(encoding="utf-8"), service.read_text(encoding="utf-8"), source)
        if mode in ("direct-avc-stack-cut-bounds", "direct-avc-stack-soft-match", "direct-avc-stack-uri", "direct-avc-stack-uri-review", "direct-avc-stack-boundary"):
            decoder_source = stage_cut_bounds_for_stack(kit, decoder_source, with_fades=mode != "direct-avc-stack-cut-bounds")
        if mode in ("direct-avc-stack-uri", "direct-avc-stack-uri-review", "direct-avc-stack-boundary"):
            source, test = stage_uri_stack(kit, source, test)
            if mode in ("direct-avc-stack-uri-review","direct-avc-stack-boundary"):
                test = stage_uri_review_control(kit, test)
            if mode == "direct-avc-stack-boundary":
                coordinator = decoder.with_name("StackPlaybackCoordinator.kt")
                test, decoder_source, service_source, coord = stage_boundary(
                    kit, test, decoder_source, service_source, coordinator.read_text(encoding="utf-8"))
                coordinator.write_text(coord, encoding="utf-8")
            bridge = project / "app/src/debug/java/com/local/listentomusic/playback/CloudUriAvc.kt"
            bridge.parent.mkdir(parents=True, exist_ok=True)
            with bridge.open("x", encoding="utf-8") as out:
                out.write(direct_avc_payload(kit, "URI_BRIDGE"))
            with (scratch / "direct_uri.c").open("x", encoding="utf-8") as out:
                out.write(descriptor_avc_source())
        decoder.write_text(decoder_source, encoding="utf-8")
        service.write_text(service_source, encoding="utf-8")
        if mode in ("direct-avc-stack-controls", "direct-avc-stack-scroll"):
            screen = project / "app/src/main/java/com/local/listentomusic/ui/StackScreen.kt"
            screen.write_text(stack_control_tags(screen.read_text(encoding="utf-8")), encoding="utf-8")
        if mode == "direct-avc-stack-scroll":
            shell = screen.with_name("GreaterArtApp.kt")
            background = screen.parent / "components/AppBackground.kt"
            shell_text, background_text = stack_scroll_hold_sources(
                shell.read_text(encoding="utf-8"), background.read_text(encoding="utf-8"))
            shell.write_text(shell_text, encoding="utf-8")
            background.write_text(background_text, encoding="utf-8")
        if mode == "direct-avc-stack-review":
            review = project / "app/src/main/java/com/local/listentomusic/ui/StackAlignmentReview.kt"
            review.write_text(stack_review_apply_source(review.read_text(encoding="utf-8")), encoding="utf-8")
        with (tests / "CloudDirectAvcStackTest.kt").open("x", encoding="utf-8") as output:
            output.write(test)
        for path, label in ((scratch / "picture-review-guard.patch", "REVIEW_PATCH"),
                            (scratch / "picture-live-transport.patch", "STACK_FLOW_PATCH")):
            begin, end = f"/* GA_{label}_BEGIN\n", f"\nGA_{label}_END */"
            if kit.count(begin) != 1 or kit.count(end) != 1:
                raise ValueError(f"Missing or duplicate Stack patch: {label}")
            body = kit.split(begin, 1)[1].split(end, 1)[0]
            if mode == "direct-avc-stack-review" and label == "REVIEW_PATCH":
                anchor = "+        if (method != StackAlignmentMethod.PICTURE) return paths == session.slots.map { it.file.path }"
                if body.count(anchor) != 1:
                    raise ValueError("Paths-only control requires the exact picture ownership guard")
                body = body.replace(anchor, anchor.replace(") return", " || CloudDirectStackProbe.pathsOnlyReviewControl) return"), 1)
            with path.open("x", encoding="utf-8") as output:
                output.write(body + "\n")
        assets = project / "app/src/androidTest/assets/ga-cloud-picture"
        output = assets / "direct-stack"
        output.mkdir()
        if mode == "direct-avc-stack-cut-bounds":
            for clip, fps, *_ in CADENCE_CASES:
                filename = f"cadence-{clip}.mp4"
                verified_stack_remux(assets / "hd" / filename, output / filename, HD[2] * fps, fps=fps)
        elif mode in ("direct-avc-stack-soft-match", "direct-avc-stack-uri", "direct-avc-stack-uri-review", "direct-avc-stack-boundary"):
            for clip, fps in enumerate((30, 24, 24, 24, 24, 24)):
                filename = f"editmix-3-{clip}.mp4"
                verified_stack_remux(assets / "hd" / filename, output / filename, HD[2] * fps, fps=fps)
        else:
            for filename, count in DIRECT_STACK_FIXTURES.items():
                verified_stack_remux(assets / "hd" / filename, output / filename, count)
    if not android and os.environ.get("GA_CLUE_REUSE") == "on":
        with (scratch/"direct_avc_reader.c").open("x", encoding="utf-8") as output:
            output.write(reuse_avc_source())
    name = "CloudDirectAvcAndroidTest.kt" if android else "CloudDirectAvcTest.kt"
    for path, body in [(scratch / "direct_avc.c", DIRECT_AVC_SOURCE),
                       (tests / name, source)]:
        with path.open("x", encoding="utf-8") as output:
            output.write(body)
    # A conflicting edit across regions must not become a confident offset.
    hd = project / "app/src/androidTest/assets/ga-cloud-picture/hd" if android else scratch / "hd"
    seed = pictures(1907, FPS * HD[2])
    encode(hd / "edited-offsets.mp4", conflicting_pictures(seed), HD)


def verify_direct_avc(path):
    suite = ET.parse(path).getroot()
    mode = os.environ.get("GA_PROBE_MODE")
    extended = mode in ("direct-avc-cadence", "direct-avc-cut-bounds", "direct-avc-edit-mix", "direct-avc-soft-match")
    if (int(suite.get("tests", "0")) != (3 if extended else 2) or int(suite.get("failures", "-1")) != 0 or
            int(suite.get("errors", "-1")) != 0 or int(suite.get("skipped", "-1")) != 0):
        raise ValueError("Direct decoder score or accuracy tests did not pass")
    output = suite.findtext("system-out") or ""
    row = direct_avc_receipt(output)
    print(f"DIRECT_AVC_HOST_SCREEN androidHeadroom={str(int(row['totalNs']) <= 22_500_000_000).lower()}")
    if mode == "direct-avc-cadence":
        verify_cadence_scores(output)
    if mode == "direct-avc-cut-bounds":
        if tuple(row["evidence"].split(",")) != P38_STACK_HASHES:
            raise ValueError("Earlier six-clip evidence changed")
        verify_cut_bounds(output)
    if mode in ("direct-avc-edit-mix", "direct-avc-soft-match"):
        if tuple(row["evidence"].split(",")) != P38_STACK_HASHES:
            raise ValueError("Earlier six-clip evidence changed")
        if mode == "direct-avc-edit-mix":
            verify_edit_mix(output)
        else:
            verify_soft_match(output)


def verify_edit_mix(output):
    # Group 1 is a genuine three-way offset tie; group 2 has one provable
    # offset despite having no hard cuts. A refusal on the latter loses a match.
    truth = {(0, 1): 20000, (0, 2): -20000, (0, 3): None, (0, 4): None,
             (0, 5): None, (1, 1): None, (2, 1): 20000}
    seen, hashes, wrong = set(), set(), []
    for line in output.splitlines():
        if not line.startswith(("EDIT_SCORE ", "EDIT_REFERENCE ")):
            continue
        print(line, flush=True)
        r = dict(token.split("=", 1) for token in line.split()[1:])
        is_ref = line.startswith("EDIT_REFERENCE ")
        key = (int(r["group"]), 0 if is_ref else int(r["id"]))
        if key in seen or (key not in truth and key not in {(0, 0), (1, 0), (2, 0)}):
            raise ValueError("Unexpected or duplicate mixed-edit result")
        seen.add(key)
        expected_frames = 576 if is_ref else 1080
        if (int(r["packets"]) != int(r["outputs"]) or int(r["outputs"]) < expected_frames or
                int(r["raw"]) != expected_frames or int(r["scored"]) != expected_frames or
                not re.fullmatch(r"[0-9a-f]{64}", r["hash"]) or r["hash"] in hashes):
            raise ValueError("Missing, duplicated, or thinned native picture evidence")
        hashes.add(r["hash"])
        if is_ref:
            if not 0 < int(r["totalNs"]) <= 45_000_000_000:
                raise ValueError("Hosted Quick deadline exceeded")
            continue
        target = truth[key]
        original = None if r["original"] == "null" else int(r["original"])
        actual = None if r["offsetUs"] == "null" else int(r["offsetUs"])
        if original is None and (actual is not None or r["status"] != "original-rejection"):
            raise ValueError("An originally rejected match was promoted")
        if actual is None and original is not None and r["status"] not in ("unsupported", "conflict", "ambiguous", "too-wide"):
            raise ValueError("Missing reason for refusal after a coarse match")
        if target is None and actual is not None:
            wrong.append(f"FALSE_MATCH group={key[0]} id={key[1]} us={actual}")
        elif target is not None and actual is None:
            wrong.append(f"LOST_MATCH group={key[0]} id={key[1]} original={original} reason={r['status']}")
        elif target is not None:
            low, high = int(r["low"]), int(r["high"])
            cuts = [int(n) for n in r["cuts"].split(",")]
            if (abs(actual-target) > 8000 or not low <= target <= high or actual != int((low+high)/2) or
                    r["status"] != "bounded" or not 0 < high-low <= 33334 or len(cuts) != 3 or min(cuts) < 6):
                wrong.append(f"WRONG_OFFSET group={key[0]} id={key[1]} us={actual} expected={target}")
    if seen != set(truth) | {(0, 0), (1, 0), (2, 0)}:
        raise ValueError("Incomplete held-out edited corpus")
    if wrong:
        raise ValueError("Held-out edit gates failed: " + "; ".join(wrong))
    print("EDIT_MIX_ACCURACY=PASS (generated video only)", flush=True)


P55_EDIT_HASHES = (
    ("8696a04aa96ec109f9bbcb32091157422ca9521992882b1d5d40a9ede2d5d0da",
     "15905343f2b01fad0bf7e77f43beaa0741e6a631cc1bf86d5c37ff298a2d4f66",
     "a1fc0a70972e178c695313bfb808e963f14257e2890392e4ca13a5b98cb52f05",
     "404e3053079828bb1640a693759b61fa3902f4f387bea7bd269818a049ac4950",
     "71c8a38bd91f9b97fee773b7248c97495ec3a95ae928d8b8b7f2a9269048a5e8",
     "c3b5bce8e8c7c70f145910d94ce603a110f934e2965b208fb92c7801a6c4de7e"),
    ("92d33b602f00167d0d18e14a177012659ef1f08e3a8a4f227a2b50be79baca68",
     "544a81415e20c0f3b9f583125df15a7cb645631d8d273ca91f8b626e8121953d"),
    ("593d444181d0fd4a3e772a805e85e6c47504c2c2978461d05a7f3b991db53e14",
     "e82e349841ca58cfc89486948798dc76f4e4e0956c61e252007b3a57370b1d5d"),
)


def verify_soft_match(output):
    truth = {(0, 1): 20000, (0, 2): -20000, (0, 3): None, (0, 4): None, (0, 5): None,
             (1, 1): None, (2, 1): 20000, (3, 1): 0, (3, 2): 24000, (3, 3): -18000,
             (3, 4): None, (3, 5): None}
    old_results = {(0, 1): ("20500", "12500", "bounded"), (0, 2): ("-20500", "-20833", "bounded"),
                   (2, 1): ("20500", "null", "unsupported")}
    guards = {"missing-region": {"soft-unsupported"}, "declined-coarse": {"hard-original-rejection"},
              "declined-hard": {"hard-conflict"}, "same-midpoint": {"soft-shape-conflict"},
              "changed-region": {"soft-time-conflict", "soft-inconsistent"}}
    expected = set(truth) | {(group, 0) for group in range(4)}
    seen, checked, hashes, wrong = set(), set(), set(), []
    for line in output.splitlines():
        if not line.startswith(("SOFT_SCORE ", "SOFT_REFERENCE ", "SOFT_GUARD ")):
            continue
        print(line, flush=True)
        r = dict(token.split("=",1) for token in line.split()[1:])
        if line.startswith("SOFT_GUARD "):
            case = r["label"]
            if case not in guards or case in checked:
                raise ValueError("Unexpected or repeated safeguard test")
            checked.add(case)
            if r["us"] != "null" or r["reason"] not in guards[case]:
                wrong.append(f"GUARD {case}: {r['us']} {r['reason']}")
            continue
        ref = line.startswith("SOFT_REFERENCE ")
        group, i = key = (int(r["group"]), 0 if ref else int(r["id"]))
        if key in seen or key not in expected or (ref != (i == 0)):
            raise ValueError("Unexpected or duplicate gradual-matching result")
        seen.add(key)
        n = ((720 if ref else 864) if group == 3 else (576 if ref else 1080))
        if (int(r["packets"]) != int(r["outputs"]) or int(r["outputs"]) < n or int(r["raw"]) != n or
                int(r["scored"]) != n or not re.fullmatch(r"[a-f0-9]{64}",r["hash"]) or r["hash"] in hashes):
            raise ValueError("Missing native source evidence for gradual test")
        hashes.add(r["hash"])
        if group < 3 and r["hash"] != P55_EDIT_HASHES[group][i]:
            raise ValueError("Not the exact pictures used in the recorded failure")
        if ref:
            if not 0 < int(r["totalNs"]) <= 45_000_000_000:
                raise ValueError("Hosted Quick deadline exceeded")
            continue
        old, hard, hard_status = r["original"], r["hard"], r["hardStatus"]
        if group < 3 and (old,hard,hard_status) != old_results.get(key, ("null","null","original-rejection")):
            raise ValueError("Did not reproduce the original held-out outcome")
        if (old == "null" or hard_status != "unsupported") and (r["us"] != hard or r["reason"] != "hard-"+hard_status):
            wrong.append(f"CHANGED PRIOR DECISION {key}")
        answer = None if r["us"] == "null" else int(r["us"])
        target = truth[key]
        if target is None:
            if answer is not None:
                wrong.append(f"FALSE_MATCH {key}: {answer}")
        elif answer is None:
            wrong.append(f"LOST_MATCH {key}: coarse={old}, {r['reason']}")
        elif abs(answer-target) > (2000 if target == 0 else 8000):
            wrong.append(f"WRONG_OFFSET {key}: {answer} for {target}")
        if target is not None and group >= 2 and answer is not None:
            counts = [int(n) for n in r["events"].split(",")]
            if (old == "null" or hard_status != "unsupported" or hard != "null" or r["reason"] != "gradual" or
                    len(counts) != 3 or min(counts) < 6 or not 0 <= int(r["holdError"]) <= 6000):
                wrong.append(f"NO HELD-OUT WITNESSES {key}")
        if int(r["fitNs"]) <= 0:
            raise ValueError("Missing time for the optional step")
    if seen != expected or checked != set(guards):
        raise ValueError("Missing clips or safeguards from the gradual test")
    if wrong:
        raise ValueError("Gradual evidence gates failed: " + "; ".join(wrong))
    print("SOFT_ACCURACY=PASS (host synthetic only)", flush=True)


def verify_cadence_scores(output):
    records = {}
    for kind in ("CADENCE_REFERENCE", "CADENCE_SCORE"):
        records[kind] = []
        for line in output.splitlines():
            if line.startswith(kind + " "):
                print(line, flush=True)
                records[kind].append(dict(item.split("=", 1) for item in line.split()[1:]))
    reference, = records["CADENCE_REFERENCE"]
    scores = records["CADENCE_SCORE"]
    if [int(score["id"]) for score in scores] != [1, 2, 3, 4, 5]:
        raise ValueError("Did not evaluate all five distinct companions")
    for row, expected in zip([reference, *scores], (576, 864, 1080, 1080, 1080, 1080), strict=True):
        if not (int(row["packets"]) == int(row["outputs"]) >= expected == int(row["raw"]) == int(row["scored"])
                and re.fullmatch(r"[0-9a-f]{64}", row["hash"])):
            raise ValueError("Lost source frames, samples or hash in cadence test")
    regions = [int(number) for number in reference["anchors"].split(",")]
    if len(regions) != 3 or min(regions) < 4 or not 0 < int(reference["totalNs"]) <= 45_000_000_000:
        raise ValueError("Incomplete three-region evidence or expired Quick budget")
    wrong = []
    for row, limits in zip(scores, CADENCE_LIMITS_US, strict=True):
        actual = None if row["offsetUs"] == "null" else int(row["offsetUs"])
        ok = actual is None if limits is None else actual is not None and limits[0] <= actual <= limits[1]
        if not ok:
            wrong.append(f"id={row['id']} actual={actual} expected={limits}")
    if wrong:
        raise ValueError("Frozen cadence accuracy gates failed: " + "; ".join(wrong))
    print("CADENCE_ACCURACY=PASS", flush=True)


P52_HASHES = (
    "3ff8a47c6087c375d02ab0b00c532e235d3bf21b432fc277133d6be15804ebd4",
    "bdc160fdf51e7b4807ccae0692c0572375e0dd3f6367fe77f235305aa8076670",
    "14d82a111241308407d02f14754155f03c915541c0a481b3c173f8774559062b",
    "3769d23730b017cfd2a67681e0123f71d17a6e2d139e1cb66c699d617b77638a",
    "a6a8e95ba822b1819c2f969fbec2d5139cad3b3b68b7e325653369a1c7d01c8f",
    "1cc4d967749bbd825428f1b12b45a31bc636f784f6cea11a3548ece2457f1da7",
)


def verify_cut_bounds(output):
    records = {}
    for line in output.splitlines():
        if line.startswith(("CUT_REFERENCE ", "CUT_SCORE ")):
            print(line, flush=True)
            row = dict(token.split("=", 1) for token in line.split()[1:])
            key = (row["family"], int(row["id"]) if line.startswith("CUT_SCORE ") else 0)
            if key in records:
                raise ValueError("Duplicate cut-bound receipt")
            records[key] = row
    if set(records) != {(f, i) for f in ("cadence", "holdout") for i in range(6)} or (
            output.splitlines().count("CUT_CHALLENGES=PASS") != 1):
        raise ValueError("Missing data or a falsification check")
    wrong = []
    for family, cases, limits in (("cadence", CADENCE_CASES, CADENCE_LIMITS_US),
                                 ("holdout", HOLDOUT_CASES, HOLDOUT_LIMITS_US)):
        for i, fps, delay, _, _ in cases:
            row = records[family, i]
            expected = fps * (24 if i == 0 else 36)
            if not (int(row["packets"]) == int(row["outputs"]) >= expected == int(row["raw"]) == int(row["scored"])
                    and re.fullmatch(r"[0-9a-f]{64}", row["hash"])):
                raise ValueError("Lost decoded evidence")
            if family == "cadence" and row["hash"] != P52_HASHES[i]:
                raise ValueError("Did not score the same pictures and timestamps as the recorded failure")
            if i == 0:
                if not 0 < int(row["totalNs"]) <= 45_000_000_000:
                    raise ValueError("Six-clip Quick expired")
                continue
            coarse = None if row["original"] == "null" else int(row["original"])
            actual = None if row["offsetUs"] == "null" else int(row["offsetUs"])
            if family == "cadence" and coarse != (0, 4500, 29500, -12500, None)[i-1]:
                raise ValueError("Did not reproduce the unchanged matcher")
            if i == 5:
                ok = coarse is None and actual is None and row["status"] == "original-rejection"
            else:
                a, b = limits[i-1]
                ok = coarse is not None and actual is not None and a <= actual <= b
                if i == 1:
                    ok = ok and coarse == actual and row["status"] == "original-cadence"
                elif row["status"] == "bounded" and actual is not None:
                    low, high = int(row["low"]), int(row["high"])
                    counts = [int(v) for v in row["cuts"].split(",")]
                    ok = (ok and len(counts) == 3 and min(counts) >= 6 and
                          low * CADENCE_HZ < delay * 1_000_000 < high * CADENCE_HZ and
                          actual == int((low + high) / 2))
                else:
                    ok = False
            if not ok:
                wrong.append(f"{family}-{i} original={coarse} refined={actual} status={row['status']}")
    if wrong:
        raise ValueError("Frozen cut-bound gates failed: " + "; ".join(wrong))
    print("CUT_BOUNDS_ACCURACY=PASS (host synthetic only)", flush=True)


def direct_avc_receipt(output):
    references = [dict(token.split("=", 1) for token in line.split()[1:])
                  for line in output.splitlines() if line.startswith("DIRECT_AVC_REFERENCE_PARITY ")]
    receipts = [dict(token.split("=", 1) for token in line.split()[1:])
                for line in output.splitlines() if line.startswith("DIRECT_AVC_QUICK ")]
    if len(receipts) != 1 or output.splitlines().count("DIRECT_AVC_NEGATIVE_CONTROLS=PASS") != 1:
        raise ValueError("Missing full-six and rejection receipts")
    if references != [{
        "packets": "594", "outputs": "594", "frames": "576",
        "packetHash": "fa939a4df5447e05ed289c8559ed3d0063c66a6ee52b3bdf73e9554c236fc858",
        "rawHash": "12ac141396adb719a787945a5209478471a5ffb5718f8b832adb4d7be8e6e8e3",
        "selectedHash": "56bea6122f9edaf50972a9a13a3a294c3aa4537c34b10c5e5764d8db07e9fd5f",
    }]:
        raise ValueError("Native pixels or timestamps differ from the original Android reference")
    row = receipts[0]
    if (row["packets"] != "5004" or row["outputs"] != "5004" or row["scored"] != "4896" or
            row["offsetsUs"] != "500000,250000,null,1000000,1500000" or
            not 0 < int(row["totalNs"]) <= 45_000_000_000):
        raise ValueError("Incomplete six-clip decode, wrong offset, or deadline miss")
    hashes = row["evidence"].split(",")
    durations = [int(ns) for ns in row["readWallNs"].split(",")]
    if (len(hashes) != 6 or hashes[0] != references[0]["selectedHash"] or
            not all(re.fullmatch(r"[a-f0-9]{64}", digest) for digest in hashes) or
            len(durations) != 6 or not all(ns > 0 for ns in durations) or
            sum(durations) != int(row["nativeNs"]) or sum(durations) >= int(row["totalNs"])):
        raise ValueError("Six independent read durations or scorer-input hashes are missing")
    for line in output.splitlines():
        if line.startswith(("DIRECT_AVC_REFERENCE_PARITY ", "DIRECT_AVC_QUICK ", "DIRECT_AVC_NEGATIVE_CONTROLS=")):
            print(line)
    return row


P38_STACK_HASHES = (
        "56bea6122f9edaf50972a9a13a3a294c3aa4537c34b10c5e5764d8db07e9fd5f",
        "17edfc5687ec9dc61e3ca462d725596d4cf48a50df79dd08dfcd3fd80a7f0021",
        "171cdb3bfdf547adb9241618724b004340ca01cefbee4150cd94217baa7dbdaa",
        "04633b0a9c7980de64ca3dca435063e7efe07e573586861a052aca0028d4dc49",
        "6dd6701d478d9f8910334fb177df8a8dbf73206260142cdfe32cd38d3607cb8c",
        "c7105239d83afad7225bc2d664f4e16e4bd413fc920e38d518f8a4e7da7c77bc",
)


def verify_direct_avc_android(log, baseline=False, low_cpu=False):
    output = log.read_text(encoding="utf-8")
    row = direct_avc_receipt(output)
    if low_cpu and tuple(row["evidence"].split(",")) != P38_STACK_HASHES:
        raise ValueError("Low CPU Quick did not keep the same evidence on all six clips")
    def records(tag):
        return [dict(token.split("=", 1) for token in line[len(tag):].split())
                for line in output.splitlines() if line.startswith(tag)]
    begins = records("DIRECT_AVC_ANDROID_BEGIN ")
    playback = records("DIRECT_AVC_PLAYBACK ")
    if len(begins) != 1 or len(playback) != 1:
        raise ValueError("Missing Android playback observation")
    play = playback[0]
    validate_playback(play)
    total_ms = int(row["totalNs"]) / 1_000_000
    if (begins[0] != {"pid": play["pid"], "source": "1920x1080"} or play["source"] != "1920x1080" or
            not 1_900 <= int(play["idleMs"]) <= 2_800 or
            not 0 <= int(play["scanMs"]) - int(total_ms) <= 1_000):
        raise ValueError("Android playback observation does not cover the exact Quick scan")
    playing_ok = all(steady_surface_playback(play, phase) for phase in ("idle", "scan"))
    print("DIRECT_AVC_PLAYBACK " + " ".join(f"{k}={v}" for k, v in play.items()))
    print(f"DIRECT_AVC_ANDROID_SCREEN scanMs={total_ms:.3f} playable={str(playing_ok).lower()}")
    if baseline:
        base, = records("pair=1 route=local ")
        validate_playback(base)
        offsets = base["offsetsUs"].split(",")
        expected = row["offsetsUs"].split(",")
        pair_ok = (base["pid"] != play["pid"] and base["timeout"] == "false" and base["failures"] == "-" and
                   base["progress"] == "0,1,2,3,4,5" and base["readAttempts"] == "6" and
                   base["source"] == "1920x1080" and base["separate"] == "6" and
                   base["fallbacks"] == "0" and base["codec"] == "c2.android.avc.decoder" and
                   base["rawOutputs"] == "5004" and base["evidence"] == row["evidence"] and
                   len(offsets) == len(expected) and all(
                       actual == "null" if target == "null" else actual != "null" and float(actual) == int(target)
                       for actual, target in zip(offsets, expected, strict=True)) and
                   0 < int(base["analysisMs"]) <= 45_000 and playing_ok and
                   all(steady_surface_playback(base, phase) for phase in ("idle", "scan")))
        print(f"DIRECT_AVC_ANDROID_BASELINE analysisMs={base['analysisMs']} timeout={base['timeout']} "
              f"progress={base['progress']} rawOutputs={base['rawOutputs']} matchedPair={str(pair_ok).lower()}")


EDGE_APK_HASHES = (
    "d3a0843590d523c76bb53392feab550e433f92c4a163bd78d4cacac0e8017b9f",
    "a1513b90fa45922d662c12d86ed2256166bed2267517be837f9554a13f0d87da",
    "65772f31bd21268ef000499e5b1c6774b79be804f6593bd843d90f275d02eec2",
    "efa2c2281ef8ecae6ba36dde101c281a1184fdfe5288e73bb6b855e8af5abe87",
    "8b07e1ec411e574c9e0509fdf5563f007b6a207705e529b8f3e0c4d2983a516c",
    "393933198c080cd41be87f71e9f9c71c119d83fb0211a78ecd3514399585fed2",
)


def verify_edge_apk(apk, expected=EDGE_APK_HASHES):
    prefix = "assets/ga-cloud-picture/direct-stack/"
    names = [f"{prefix}editmix-3-{i}.mp4" for i in range(len(expected))]
    with zipfile.ZipFile(apk) as z:
        if sorted(n for n in z.namelist() if n.startswith(prefix) and not n.endswith("/")) != names:
            raise ValueError("Wrong set of packaged Stack fixture paths")
        for name, digest in zip(names, expected):
            with z.open(name) as contents:
                if hashlib.file_digest(contents, "sha256").hexdigest() != digest:
                    raise ValueError("Packaged Stack fixture bytes changed: " + name)
    print("STACK_BOUNDARY_APK_FIXTURES exact=6 source=P64 verifiedBeforeBoot=true", flush=True)


def luma_evidence(data, plane=False):
    """Compare every original input/output PTS and every luma byte; exclude only elapsed-time tags."""
    digest, counts, timing = hashlib.sha256(), {c: 0 for c in "WEPDFH"}, {}
    pos, ended, last = 0, False, None
    while pos < len(data):
        begin = pos
        if ended or len(data) - pos < 9:
            raise ValueError("Incomplete native picture record")
        kind = chr(data[pos])
        n = int.from_bytes(data[pos+1:pos+9], "big", signed=True)
        pos += 9
        if kind in counts:
            size = 256 if kind == "F" else 32 if kind == "H" else 0
            if (size > len(data)-pos or (kind == "F" and last != ("D", n)) or
                    (kind == "H" and (not plane or last != ("F", n)))):
                raise ValueError("Missing or disconnected exact-picture evidence")
            pos += size
            counts[kind] += 1
            digest.update(data[begin:pos])
        elif kind in "SRCL" and kind not in timing and n >= 0:
            timing[kind] = n
        elif kind == "Z" and n == 0:
            ended = True
        else:
            raise ValueError(f"Unknown, repeated, or invalid native record {kind}")
        last = (kind, n)
    if not ended or set(timing) != set("SRCL") or counts["W"] != counts["E"] or (
            plane and counts["H"] != counts["F"]):
        raise ValueError("Incomplete timing/window/full-luma records")
    return digest.hexdigest(), counts, timing


def luma_screen(scratch, phase):
    if (os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or
            os.environ.get("GA_PROBE_MODE") != "direct-avc-luma-screen" or
            not scratch.resolve().is_relative_to(Path(os.environ["RUNNER_TEMP"]).resolve())):
        raise ValueError("This screen is restricted to the approved disposable host")
    arms = ("current", "luma")
    color = scratch / "moving-color.mp4"
    clips = [scratch / "six" / f"editmix-3-{i}.mp4" for i in range(6)]
    record = scratch / "first-luma-pair.json"
    if phase == "first":
        # A non-neutral High-profile B-frame control, not a color filter on grayscale input.
        subprocess.run(["ffmpeg","-v","error","-nostdin","-n","-f","lavfi","-i",
                        "testsrc2=size=1920x1080:rate=30:duration=4","-an","-threads","1",
                        "-c:v","libx264","-preset","veryfast","-crf","20","-profile:v","high","-bf","3",
                        "-g","60","-pix_fmt","yuv420p",str(color)],check=True,timeout=100)
        kinds = subprocess.check_output(["ffprobe","-v","error","-select_streams","v:0","-show_frames",
                    "-show_entries","frame=pict_type","-of","json",str(color)],timeout=30)
        pictures = [q["pict_type"] for q in json.loads(kinds)["frames"]]
        sample = subprocess.check_output(["ffmpeg","-v","error","-threads","1","-i",str(color),"-frames:v","1",
                                          "-pix_fmt","yuv420p","-f","rawvideo","pipe:1"],timeout=20)
        pixels = 1920*1080
        chroma = [sum(abs(x-128)>12 for x in p) for p in (sample[pixels:pixels+pixels//4],sample[pixels+pixels//4:])]
        if len(pictures) != 120 or not {"I","P","B"} <= set(pictures) or len(sample)!=pixels*3//2 or min(chroma)<pixels//40:
            raise ValueError("Color challenge lacks active U/V, 120 frames, or picture reordering")
        print(f"LUMA_COLOR frames=120 bFrames={pictures.count('B')} nonNeutralU={chroma[0]} nonNeutralV={chroma[1]}",flush=True)
        clips[0].parent.mkdir()
        for i, clip in enumerate(clips):
            fps = 30 if i == 0 else 24
            verified_stack_remux(scratch/"hd"/clip.name,clip,72*fps,fps=fps)
            with clip.open("rb") as f:
                if hashlib.file_digest(f,"sha256").hexdigest()!=EDGE_APK_HASHES[i]:
                    raise ValueError("Frozen Stack input differs: "+clip.name)
        source = (scratch/"direct_avc.c").read_text()
        if source != DIRECT_AVC_SOURCE:
            raise ValueError("The baseline reader is no longer the archived implementation")
        all_y = """
            struct AVSHA *digest = av_sha_alloc();
            uint8_t sum[32];
            if (!digest || av_sha_init(digest, 256) < 0) return -1;
            for (int line = 0; line < height; line++)
                av_sha_update(digest, frame->data[0] + line * frame->linesize[0], width);
            av_sha_final(digest, sum);
            av_free(digest);
            if (tagged_time('H', pts) < 0 || fwrite(sum, 1, sizeof(sum), stdout) != sizeof(sum)) return -1;
"""
        control = {}
        for arm in arms:
            # Use two FFmpeg libraries so enabling optional gray branches cannot slow the measured baseline.
            env = dict(os.environ, PKG_CONFIG_LIBDIR=str(scratch/f"lib-{arm}"/"lib/pkgconfig"), PKG_CONFIG_PATH="")
            flags = shlex.split(subprocess.check_output(["pkg-config","--static","--cflags","--libs",
                               "libavformat","libavcodec","libavutil"],text=True,env=env))
            code = source
            anchor = "    codec->pkt_timebase = stream->time_base;"
            if code.count(anchor)!=1:
                raise ValueError("Unexpected decoder setup")
            if arm == "luma": code = code.replace(anchor, "    codec->flags |= AV_CODEC_FLAG_GRAY;\n"+anchor)
            for proof in (False,True):
                c = scratch / f"reader-{arm}{'-proof' if proof else ''}.c"
                timing_line = "            timing->sample += now_ns() - begin;"
                if code.count(timing_line)!=1: raise ValueError("Unexpected sample location")
                includes = "#include <libavutil/intreadwrite.h>"
                if code.count(includes)!=1: raise ValueError("Unexpected reader includes")
                c.write_text(code.replace(includes, includes+"\n#include <libavutil/sha.h>\n#include <libavutil/mem.h>")
                             .replace(timing_line,all_y+timing_line) if proof else code)
                subprocess.run(["cc","-O3","-Wall","-Wextra","-Werror","-DGA_DIRECT_AVC_LOW_CPU",str(c),
                                *flags,"-o",str(c.with_suffix(""))],check=True)
                deps=subprocess.check_output(["ldd",str(c.with_suffix(""))],text=True)
                if any(n in deps for n in ("libavformat.so","libavcodec.so","libavutil.so")):
                    raise ValueError("Reader linked system FFmpeg instead of the pinned static build")
            out=subprocess.check_output([str(scratch/f"reader-{arm}-proof"),str(color),"1920","1080","0","4000000"],timeout=45)
            sig, count, _=luma_evidence(out,plane=True)
            if count["F"]!=120 or count["D"] !=120 or count["H"]!=120 or count["W"]!=1:
                raise ValueError("Incomplete full-plane color comparison")
            control[arm]=sig
            print(f"LUMA_FULL_PLANE arm={arm} fullFrames=120 digest={sig}",flush=True)
        if control["current"]!=control["luma"]:
            raise ValueError("Gray mode changed timestamps or full-resolution luma on the colored clip; stop")
        prior=[]
    else:
        prior=json.loads(record.read_text())
        if len(prior)!=2 or [(n["pair"],n["arm"]) for n in prior]!=[(1,"current"),(1,"luma")]:
            raise ValueError("Missing first qualified pair")
    for pair in ([1] if phase == "first" else range(2,6)):
        for arm in (arms if pair%2 else tuple(reversed(arms))):
            # Equal, declared warm OS file cache; each native analysis starts in a fresh process.
            for clip in clips:
                with clip.open("rb") as f:
                    while f.read(1024*1024): pass
            live = subprocess.Popen(["ffmpeg","-v","error","-nostdin","-stats_period","0.1","-progress","pipe:1",
                   "-re","-stream_loop","-1","-threads","1","-i",str(color),"-map","0:v:0","-f","null","-"],
                   stdout=subprocess.PIPE,text=True)
            stats=[0]; ready=threading.Event()
            def observe():
                for line in live.stdout:
                    if line.startswith("frame="):
                        stats[0]=int(line.split("=",1)[1])
                        if stats[0]>=15: ready.set()
            observer=threading.Thread(target=observe,daemon=True);observer.start()
            try:
                if not ready.wait(9): raise ValueError("Concurrent color decoder did not start")
                first=stats[0]; start=time.monotonic(); end=start+45
                totals={k:0 for k in "PDFSRCL"}; sigs=[]
                for i,clip in enumerate(clips):
                    # Exact 72 s QUICK plan: eight seconds per third; companions extend each end two seconds.
                    bounds=([8,16,32,40,56,64] if i==0 else [6,18,30,42,54,66])
                    left=end-time.monotonic()
                    if left<=0: raise ValueError("Six-file acquisition exceeded 45 seconds")
                    data=subprocess.check_output([str(scratch/f"reader-{arm}"),str(clip),"1920","1080",
                                       *[str(n*1000000) for n in bounds]],timeout=left)
                    sig,counts,timers=luma_evidence(data); sigs.append(sig)
                    if (counts["W"]!=3 or counts["P"]!=(744 if i==0 else 882) or counts["D"]!=counts["P"]
                            or counts["F"]!=(720 if i==0 else 864)):
                        raise ValueError("Incorrect packet, decoded-frame, or evidence count on "+clip.name)
                    for k in "PDF": totals[k]+=counts[k]
                    for k in "SRCL": totals[k]+=timers[k]
                elapsed=time.monotonic()-start
                fps=(stats[0]-first)/elapsed
                if live.poll() is not None or not 25<=fps<=35 or elapsed>45: raise ValueError(f"Unqualified load/deadline: {fps=:.2f} {elapsed=:.3f}")
            finally:
                live.terminate()
                try: live.wait(timeout=4)
                except subprocess.TimeoutExpired: live.kill(); live.wait()
                observer.join(timeout=2)
            row=dict(pair=pair,arm=arm,seconds=elapsed,fps=fps,hashes=sigs,totals=totals)
            print(f"LUMA_ARM pair={pair} arm={arm} seconds={elapsed:.6f} loadFps={fps:.2f} packets={totals['P']} "
                  f"outputs={totals['D']} grids={totals['F']} seekMs={totals['S']/1e6:.2f} demuxMs={totals['R']/1e6:.2f} "
                  f"decodeMs={totals['C']/1e6:.2f} sampleMs={totals['L']/1e6:.2f} "
                  f"evidence={','.join(sigs)}",flush=True)
            if prior and sigs!=prior[0]["hashes"]: raise ValueError("PTS, packet sequence or exact scoring pixels changed; stop")
            prior.append(row)
        if abs(prior[-1]["fps"]-prior[-2]["fps"])>3: raise ValueError("Concurrent decode rates do not match")
    if phase=="first":
        record.write_text(json.dumps(prior))
        return
    if len(prior)!=10: raise ValueError("Five qualified acquisition pairs are required")
    times={a:[x["seconds"] for x in prior if x["arm"]==a] for a in arms}
    old,new=(median(times[a]) for a in arms)
    gain=(old-new)/old
    print(f"LUMA_SCREEN currentMedian={old:.6f} lumaMedian={new:.6f} "
          f"currentSlowest={max(times['current']):.6f} lumaSlowest={max(times['luma']):.6f} "
          f"gainPct={100*gain:.2f} advance={str(gain>=.2).lower()} scope=native-host-acquisition-only",flush=True)
    if gain<.2: raise ValueError("Less than 20 percent native acquisition improvement; do not promote")


def cold_cost_sources(bridge, test, kit):
    def once(text, before, after):
        if text.count(before) != 1:
            raise ValueError("Cold-cost observer does not match the pinned UI or reader: " + before[:70])
        return text.replace(before, after, 1)
    entry = "                    val bytes = readSlice(asset.parcelFileDescriptor.fd,"
    bridge = once(bridge, entry, """                    val tid = android.os.Process.myTid()
                    val sched = java.io.File("/proc/thread-self/schedstat")
                    fun waitNs(): Long? = try {
                        sched.readText().trim().split(Regex("\\\\s+")).getOrNull(1)?.toLongOrNull()
                    } catch (_: java.io.IOException) { null } catch (_: SecurityException) { null }
                    val outerStart = System.nanoTime()
                    val wait0 = waitNs()
                    val cpu0 = android.os.SystemClock.currentThreadTimeMillis()
                    val wall0 = System.nanoTime()
""" + entry)
    end = "                    currentCoroutineContext().ensureActive()"
    bridge = once(bridge, end, """                    val wall1 = System.nanoTime()
                    val cpuMs = android.os.SystemClock.currentThreadTimeMillis() - cpu0
                    val wait1 = waitNs()
                    val bound = wall0 - outerStart + (System.nanoTime() - wall1)
                    val wait = if (wait0 != null && wait1 != null && wait1 >= wait0) wait1 - wait0 else -1L
                    android.util.Log.i("GA-DirectAvcStack", "STACK_COST_CLOCK tid=$tid start=$wall0 end=$wall1 " +
                        "cpuMs=$cpuMs waitNs=$wait boundNs=$bound ok=${bytes != null} nice=${android.os.Process.getThreadPriority(tid)}")
""" + end)
    anchor = "                    hashes += reader.selectedHash(windows, input.frames)"
    test = once(test, anchor, anchor + """
                    Log.i(tag, "STACK_COST_STAGE slot=$index outerNs=${input.nativeNs} seekNs=${input.seekNs} " +
                        "demuxNs=${input.demuxNs} decodeNs=${input.decodeNs} gridNs=${input.lumaNs} " +
                        "shapeNs=${input.sampleNs} packets=${input.packets} outputs=${input.output} " +
                        "grids=${input.raw} hash=${hashes.last()}")
""".rstrip())
    review = "                    val reviewMs = SystemClock.elapsedRealtime() - tap"
    test = once(test, review, review + '\n                    Log.i(tag, "STACK_COST_REVIEW tapToReviewMs=$reviewMs proposedUs=${proposed.us()}")')
    start_tap = '                    if (traceStack) Trace.beginAsyncSection("GA_STACK_SCAN", 2)\n                    align.performClick()'
    test = once(test, start_tap, start_tap.replace("align.performClick()", "align.assertIsDisplayed().performTouchInput { click() }"))
    show = '                    compose.onNodeWithText("Review offsets").performClick()'
    test = once(test, show, show.replace('.performClick()', '.assertIsDisplayed().performTouchInput { click() }'))
    sheet = '                    val reviewList = compose.onNodeWithTag("STACK_ALIGNMENT_REVIEW_LIST").assertIsDisplayed()'
    test = once(test, sheet, sheet + '\n                    Log.i(tag, "STACK_COST_SHEET fromAlignMs=${SystemClock.elapsedRealtime() - tap}")')
    committed = "                    check(offsets() == expectedOffsets && StackPlayback.state.value.slots.all { it.alignmentScale == 1.0 })"
    test = once(test, committed, committed + '\n                    Log.i(tag, "STACK_COST_APPLY fromTapMs=$resumeMs actualUs=${offsets().us()}")')
    test = once(test, 'import androidx.compose.ui.test.assertIsDisplayed',
                'import androidx.compose.ui.test.isDisplayed\nimport androidx.compose.ui.test.assertIsDisplayed')
    start = "                    for ((file, value) in companions.zip(expected)) {"
    stop = "                    check(offsets() == original && playingAll())"
    if test.count(start) != 1:
        raise ValueError("Cold test must start with the original Review scroll driver")
    a = test.index(start)
    test = test[:a] + direct_avc_payload(kit, "URI_USER_REVIEW") + test[test.index(stop, a):]
    test = once(test, "                    action.performClick()",
                "                    action.assertIsDisplayed().performTouchInput { click() }")
    return bridge, test


def cold_cost_stage(scratch):
    if (os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("GA_PROBE_MODE") != "direct-avc-stack-uri"
            or not scratch.resolve().is_relative_to(Path(os.environ["RUNNER_TEMP"]).resolve())):
        raise ValueError("Cold-cost instrumentation belongs only in the disposable selected-file build")
    src = Path(os.environ["GITHUB_WORKSPACE"]) / "greater-art-source/greater-art/app/src"
    package = "java/com/local/listentomusic/playback"
    bridge = src / "debug" / package / "CloudUriAvc.kt"
    test = src / "androidTest" / package / "CloudDirectAvcStackTest.kt"
    if (scratch / "direct_uri.c").read_text() != descriptor_avc_source():
        raise ValueError("The native decoder or descriptor implementation changed")
    kit = Path(__file__).with_name("CloudPictureProbeTest.kt").read_text(encoding="utf-8")
    sources = cold_cost_sources(bridge.read_text(), test.read_text(), kit)
    for path, body in zip((bridge, test), sources, strict=True):
        path.write_text(body, encoding="utf-8")


def clue_frame_errors(reference_pts, target_pts, wanted, actual):
    """Score displayed frame identity (half-open PTS intervals), not a rounded millisecond tolerance."""
    points = [t for t in reference_pts if any(a <= t < b for a,b in ((2,4),(24,26),(67,69)))]
    if (not points or any(not any(a<=t<b for t in points) for a,b in ((2,4),(24,26),(67,69))) or
            any(b<=a for a,b in zip(target_pts,target_pts[1:]))):
        raise ValueError("Unusable held-out presentation timestamps")
    def frame(t):
        if not target_pts[0] <= t < target_pts[-1]:
            raise ValueError("Held-out instant outside a known display interval")
        return bisect_right(target_pts,t)-1
    changes = [frame(t+actual)-frame(t+wanted) for t in points]
    return len(points), sum(v!=0 for v in changes), max(map(abs,changes))


def stage_preroll_trace(body):
    """Copy the existing completed native receipt. Never change the packets, decoder or scorer."""
    edits = [
        ("ActiveReaders(paths.first(),root,deadline) else null",
         """ActiveReaders(paths.first(),root,deadline) { path, plan, receipt, number ->
                val slot=paths.indexOf(path)
                check(slot>=0)
                val directory=Files.createDirectories(root.resolve("preroll-trace").resolve(g).resolve(slot.toString()))
                val suffix=plan.joinToString("_") { "${it.startUs}-${it.endUs}" }
                Files.copy(receipt,directory.resolve("$number@${suffix}.frames"))
            } else null"""),
        ("class ActiveReaders(val leader:String, val home:Path, val deadline:Long)",
         "class ActiveReaders(val leader:String, val home:Path, val deadline:Long, "
         "val observe:(String,List<StackPictureWindow>,Path,Int)->Unit)"),
        ("inner class Session(name:String) : AutoCloseable {",
         "inner class Session(name:String) : AutoCloseable {\n            var reports=0"),
        ("            session.request(plan)\n",
         "            session.request(plan)\n            observe(name,plan,session.out,session.reports++)\n"),
    ]
    for old,new in edits:
        if body.count(old)!=1: raise ValueError("P74 observer anchor changed: "+old)
        body=body.replace(old,new,1)
    return body


def read_preroll_receipt(data, plan):
    """Parse P74's big-endian window/packet/decoded/luma records, including frames outside the window."""
    at=0; windows=[]; current=None; footer=[]; packets=0
    while at<len(data):
        if at+9>len(data): raise ValueError("Truncated native timestamp")
        tag=chr(data[at]); t=int.from_bytes(data[at+1:at+9],"big",signed=True); at+=9
        if tag=="W" and not footer and current is None and t==len(windows)<len(plan):
            current=({},{}); windows.append(current)
        elif tag=="P" and current is not None:
            packets+=1
        elif tag=="D" and current is not None:
            decoded,raw=current; start,end=plan[len(windows)-1]
            if decoded and t<=next(reversed(decoded)): raise ValueError("Non-increasing frame timestamps")
            decoded[t]="lead" if t<start else "tail" if t>=end else "picture"
        elif tag=="F" and current is not None and at+GRID<=len(data):
            decoded,raw=current
            if not decoded or next(reversed(decoded))!=t or decoded[t]!="picture" or t in raw:
                raise ValueError("Unbound or repeated luma record")
            raw[t]=data[at:at+GRID]; at+=GRID
        elif tag=="E" and current is not None and t==len(windows)-1:
            decoded,raw=current
            if not decoded or {p for p,kind in decoded.items() if kind=="picture"}!=raw.keys():
                raise ValueError("Not every in-window frame has its native grid")
            current=None
        elif current is None and len(windows)==len(plan) and len(footer)<5 and tag=="SRCLZ"[len(footer)] and t>=0:
            if tag=="Z" and (t!=0 or at!=len(data)): raise ValueError("Invalid end of receipt")
            footer.append(t)
        else: raise ValueError("Unexpected native record: "+tag)
    if len(footer)!=5: raise ValueError("Missing native footer")
    return windows,packets,footer[2]


def preroll_file_metrics(requests, witness=None):
    """Scope frame identity to ONE input in ONE scan. Do not use fixture names as evidence."""
    from collections import Counter
    totals=Counter(); previous={}; prior_lead=set(); prior_raw={}; search=set(); search_lead=set()
    for req,windows in enumerate(requests):
        seen_this={}; lead_this=set(); raw_this={}
        for window,(decoded,raw) in enumerate(windows):
            d=set(decoded); lead={t for t,k in decoded.items() if k=="lead"}
            tail={t for t,k in decoded.items() if k=="tail"}
            totals.update(windows=1,decoded=len(d),lead=len(lead),tail=len(tail),picture=len(raw),
                          crossRequest=len(d & previous.keys()),withinRequestOnly=len((d & seen_this.keys())-previous.keys()),
                          repeatLead=len(lead & previous.keys()),leadTwice=len(lead & prior_lead),
                          fromSearch=len(d & search),fromSearchToLead=len(lead & search),
                          searchLeadAgain=len(lead & search_lead),priorLeadNowPicture=len(raw.keys() & prior_lead),
                          previousGrid=len(raw.keys() & prior_raw.keys()),
                          cachedPictureWindows=int(bool(raw) and raw.keys()<=prior_raw.keys()),
                          decodedWindows=int(bool(raw) and raw.keys()<=previous.keys()))
            for t,grid in raw.items():
                if (t in prior_raw and grid!=prior_raw[t]) or (t in raw_this and grid!=raw_this[t]):
                    raise ValueError("Equal PTS, different picture bytes in the same file")
            if witness is not None and d & previous.keys():
                # Preserve the source PTS and previous/current role so a partial GOP cannot masquerade as a cache hit.
                witness(req,window,[(t,previous[t],k) for t,k in decoded.items() if t in previous])
            seen_this.update(decoded); lead_this.update(lead); raw_this.update(raw)
        if req==0: search=set(seen_this); search_lead=set(lead_this)
        previous.update(seen_this); prior_lead.update(lead_this); prior_raw.update(raw_this)
    totals["reads"]=len(requests)
    return totals


def challenge_preroll_trace():
    def record(t,n): return t.encode()+int(n).to_bytes(8,"big",signed=True)
    def receipt():
        return (record("W",0)+record("P",10)+record("D",10)+record("P",20)+record("D",20)+
                record("F",20)+bytes(GRID)+record("P",30)+record("D",30)+record("E",0)+
                b"".join(record(t,0) for t in "SRCLZ"))
    data=receipt(); w,p,_=read_preroll_receipt(data,[(20,30)])
    if p!=3 or tuple(w[0][0].values())!=("lead","picture","tail"): raise ValueError("Region control failed")
    shifted=({10:"lead",20:"lead",30:"picture"},{30:bytes(GRID)})
    same=preroll_file_metrics([w,[shifted]]); separate=preroll_file_metrics([[shifted]])
    if (same["crossRequest"],same["leadTwice"],same["fromSearchToLead"],same["previousGrid"],
        separate["fromSearch"],preroll_file_metrics([w,w])["cachedPictureWindows"])!=(3,1,2,0,0,1):
        raise ValueError("Missed a known duplicate or counted timestamps from a different file")
    for corrupt in (data[:-3],data.replace(record("D",20),record("D",21),1)):
        try: read_preroll_receipt(corrupt,[(20,30)])
        except ValueError: continue
        raise ValueError("Corrupted observer control passed")
    print("PREROLL_CONTROL knownOverlap=true separateFiles=true changedPtsRejected=true truncatedRejected=true",flush=True)


def report_preroll_trace(root,rows,truth):
    from collections import Counter
    for row in rows:
        g=row["group"]; total=Counter()
        for slot in range(len(truth[g])+1):
            folder=root/g/str(slot)
            receipts=sorted(folder.glob("*.frames"),key=lambda x:int(x.stem.split("@")[0]))
            if not receipts: raise ValueError("Missing trace for a file")
            requests=[]; packets=0; codec=0
            for i,f in enumerate(receipts):
                n,spans=f.stem.split("@")
                if int(n)!=i: raise ValueError("Missing or repeated same-file request")
                plan=[tuple(map(int,w.split("-"))) for w in spans.split("_")]
                if any(len(w)!=2 or not 0<=w[0]<w[1] for w in plan): raise ValueError("Invalid window label")
                windows,p,c=read_preroll_receipt(f.read_bytes(),plan)
                requests.append(windows); packets+=p; codec+=c
                for j,((d,raw),(lo,hi)) in enumerate(zip(windows,plan,strict=True)):
                    print(f"PREROLL_WINDOW group={g} slot={slot} request={i} window={j} startUs={lo} endUs={hi} "
                          f"firstPts={next(iter(d))} lastPts={next(reversed(d))} decoded={len(d)} raw={len(raw)}",flush=True)
            def witness(req,window,shared):
                for first in range(0,len(shared),64):
                    pts=",".join(f"{t}:{old[0]}{new[0]}" for t,old,new in shared[first:first+64])
                    print(f"PREROLL_REPEAT group={g} slot={slot} request={req} window={window} "
                          f"batch={first//64} ptsUs={pts}",flush=True)
            m=preroll_file_metrics(requests,witness);m["packets"]=packets;m["codecNs"]=codec
            total.update(m)
            print(f"PREROLL_FILE group={g} slot={slot} "+" ".join(f"{k}={v}" for k,v in m.items()),flush=True)
        if (total["reads"],total["decoded"],total["packets"],total["codecNs"])!=tuple(
                int(row[k]) for k in ("reads","decoded","packets","decodeNs")):
            raise ValueError("Trace does not reconcile to P74 native work")
        if total["decoded"]!=total["lead"]+total["picture"]+total["tail"]:
            raise ValueError("Unclassified decoded frame")
        print(f"PREROLL_GROUP group={g} "+" ".join(f"{k}={v}" for k,v in total.items()),flush=True)


def clue_benchmark(scratch):
    if (os.environ.get("RUNNER_ENVIRONMENT")!="github-hosted" or os.environ.get("GITHUB_ACTIONS")!="true" or
            os.environ.get("GA_PROBE_MODE")!="direct-avc-soft-match" or
            not scratch.resolve().is_relative_to(Path(os.environ["RUNNER_TEMP"]).resolve())):
        raise ValueError("Generated clip experiment belongs on the approved hosted runner")
    project=Path(os.environ["GITHUB_WORKSPACE"])/"greater-art-source/greater-art"
    kt=project/"app/src/test/java/com/local/listentomusic/playback/CloudDirectAvcTest.kt"
    xml=project/"app/build/test-results/testDebugUnitTest/TEST-com.local.listentomusic.playback.CloudDirectAvcTest.xml"
    suite="com.local.listentomusic.playback.CloudDirectAvcTest"
    def gradle(methods,env):
        args=["bash","./gradlew",":app:testDebugUnitTest","--rerun","--no-build-cache","--console=plain"]
        for name in methods: args.extend(["--tests",name])
        subprocess.run(args,cwd=project,env=env,check=True,timeout=720)
        return ET.parse(xml).getroot()
    # First run the archived scorer and all its original negative controls, without any test edits.
    env=dict(os.environ,GA_DIRECT_AVC_SCRATCH=str(scratch))
    gradle([suite,"com.local.listentomusic.playback.StackPictureAlignmentTest"],env)
    verify_direct_avc(xml)
    kit=Path(__file__).with_name("CloudPictureProbeTest.kt").read_text(encoding="utf-8")
    body=kt.read_text(encoding="utf-8")
    marker="    private fun checkDeadline(deadline: Long)"
    if body.count(marker)!=1 or "private fun softFit(" not in body:
        raise ValueError("Unexpected pinned native/scorer test")
    capture="stackPictureFrame(time, grid)?.let(frames::add)"
    if body.count(capture)!=1: raise ValueError("Unexpected retained-picture hook in the disposable scorer")
    body=body.replace(capture,"stackPictureFrame(time, grid)?.let { f -> frames.add(f); "
        "if (keepFadePixels) fadePixels[f]=ByteArray(grid.size) { grid[it].toInt().toByte() } }",1)
    decoded="                    last = value\n                    outputs++"
    if body.count(decoded)!=1: raise ValueError("Unexpected decoded frame timestamp receipt")
    body=body.replace(decoded,decoded+"""
                    decodedEvidence?.let { digest ->
                        val witnessed=if (perturbNextObservedPts) value+1 else value
                        perturbNextObservedPts=false
                        digest.update(stamp.putLong(0,witnessed).array())
                    }""",1)
    body=body.replace(marker,"\n".join(direct_avc_payload(kit,t) for t in
                      ("CLUE","CLUE_CUT_FADE","CLUE_EXTEND","READER_POOL","CLUE_HOST"))+"\n"+marker,1)
    trace_preroll=os.environ.get("GA_PREROLL_TRACE")=="on"
    if trace_preroll:
        challenge_preroll_trace()
    kt.write_text(body,encoding="utf-8")
    print("CLUE_SOURCE compiledFixtureInputSha256="+hashlib.sha256(body.encode()).hexdigest(),flush=True)
    # This oracle runs outside the matcher and the timed scan. It sees the generator truth; the matcher does not.
    truth={"3":[0,24000,-18000,None,None],"0":[20000,-20000,None,None,None],"1":[None],"2":[20000],
           "clean":[500000,250000,None,1000000,1500000],"edit":[None],"wide":[None]}
    clean=["reference","shift-500ms","shift-250ms","unrelated","shift-1000ms","shift-1500ms"]
    stamps={}
    def times(group,i):
        name=clean[i] if group=="clean" else f"editmix-{group}-{i}"
        if name not in stamps:
            path=scratch/"hd"/(name+".mp4")
            raw=json.loads(subprocess.check_output(["ffprobe","-v","error","-threads","1","-select_streams","v:0",
                "-show_frames","-show_entries","stream=time_base,width,height:frame=best_effort_timestamp",
                "-of","json",str(path)],timeout=90))
            stream,=raw["streams"]
            if (stream["width"],stream["height"])!=(1920,1080): raise ValueError("Fixture resolution changed")
            unit=Fraction(stream["time_base"])
            pts=[int(z["best_effort_timestamp"])*unit for z in raw["frames"]]
            if len(pts)<72*24 or any(b<=a for a,b in zip(pts,pts[1:])): raise ValueError("Incomplete real frame PTS")
            stamps[name]=pts
        return stamps[name]
    seen_pid=set()
    def arm(which,kind,blind=False,proof="off"):
        tree=gradle([suite+".shortPictureClueProbe"],dict(env,GA_CLUE_ARM=which,GA_CLUE_SET=kind,
                   GA_CLUE_BLIND_REPLAY="on" if blind else "off",GA_READER_PROOF=proof))
        if tree.get("tests")!="1" or tree.get("errors")!="0" or tree.get("failures")!="0":
            raise ValueError("Missing actual reference/companion experiment")
        result=[]
        faults=[]
        for line in (tree.findtext("system-out") or "").splitlines():
            if not line.startswith("CLUE_RUN "): continue
            print(line,flush=True)
            row=dict(t.split("=",1) for t in line.split()[1:])
            g=row["group"]; values=[None if x=="null" else int(x) for x in row["offsetUs"].split(",")]
            if row["arm"]!=which or len(values)!=len(truth[g]) or not 0<int(row["wallNs"])<=45_000_000_000:
                raise ValueError("Invalid measurement, incomplete comparison, or timeout")
            if test_fades and int(row["wallNs"])>=45_000_000_000: faults.append("Quick reached 45 seconds")
            order=[3,5,1,4,2] if blind and len(values)==5 else list(range(1,len(values)+1))
            if blind:
                values=[values[order.index(i)] for i in range(1,len(values)+1)]
            row["canonical"]=tuple(values)
            held=wrong=0
            if not 0<int(row["scored"])<=int(row["decoded"])<=int(row["packets"]): raise ValueError("Missing decoder counts")
            if which=="reuse":
                if not (1<=int(row["maxActive"])<=2 and 1<=int(row["opens"])<=len(values)+1):
                    faults.append(f"{g}: unbounded or missing native reader")
                if g in ("3","0","clean") and not (int(row["opens"])==6 and int(row["reads"])>6):
                    faults.append(f"{g}: a six-file scan did not reuse its readers")
            elif int(row["opens"])!=int(row["reads"]): faults.append("Non-reusing control did not open per read")
            if g=="3" or (test_fades and g in ("0","clean")):
                rate=(int(row["playbackLast"])-int(row["playbackFirst"]))*1e9/int(row["wallNs"])
                print(f"CLUE_HOST_LOAD arm={which} group={g} framesPerSecond={rate:.2f} load=independent-1080p30-decode",flush=True)
                if not 26<=rate<=34: faults.append("host playback load did not stay at the source rate")
            if g=="3":
                if which=="baseline" and (values!=[132,24225,-17676,None,None] or int(row["decoded"])!=5154 or int(row["scored"])!=5040):
                    raise ValueError("Existing six-file scorer or decoded baseline diverged")
                if which!="baseline" and int(row["lead"]) not in (0,1,2): faults.append("no chosen reference clue")
            if which in ("adaptive","cutfade","reuse"):
                if int(row["lead"])>=0 and any(int(b)-int(a)!=6_000_000 for a,b in
                        (w.split(":") for w in row["windows"].split(","))):
                    raise ValueError("Search used a different length than six seconds")
                for receipt in ([] if row["trials"]=="-" else row["trials"].split(";")):
                    slot,trace=receipt.split("=",1)
                    slot=str(order[int(slot)-1])
                    steps=[step.split(":") for step in trace.split("/")]
                    sizes=[list(map(int,s[0].split("."))) for s in steps]
                    if sizes[0]!=[6,6,6]: raise ValueError("Verification did not start at six seconds")
                    for prev,oldsize,newsize in zip(steps,sizes,sizes[1:]):
                        diff=[b-a for a,b in zip(oldsize,newsize,strict=True)]
                        if sorted(diff)!=[0,0,2] or max(newsize)>10: raise ValueError("Nonlocal extension")
                        region=diff.index(2)
                        counts=list(map(int,prev[1].split(".")))
                        if not ((prev[2] in ("hard-unsupported","soft-unsupported") and counts[region]<6) or
                                (prev[2]=="hard-bounded" and prev[6]=="multi")):
                            raise ValueError("Extended a region without weak evidence")
                    if steps[-1][6]=="multi" and values[int(slot)-1] is not None:
                        faults.append(f"{g}/{slot}: accepted an unresolved frame choice")
                    if which in ("cutfade","reuse") and g in ("0","clean") and truth[g][int(slot)-1] is not None and values[int(slot)-1] is not None:
                        last=steps[-1]; note=last[7].split(".")
                        if g=="0" and not (last[2]=="cut-and-fade" and last[6]=="one" and note[0]=="cut-and-fade" and
                                min(map(int,last[1].split(".")))>=6 and len(note)==5 and min(map(int,note[1:4]))>=2 and
                                0<=int(note[4])<=6000 and int(last[4])<int(last[3])<int(last[5])):
                            faults.append(f"{g}/{slot}: missing independent cut-and-fade evidence")
                        if g=="clean" and not (last[2]=="cutpair" and note[0]=="fast" and min(map(int,note[1:]))>=6):
                            faults.append(f"{g}/{slot}: missing before/after pair evidence")
            for i,(v,wanted) in enumerate(zip(values,truth[g],strict=True),1):
                if v is None or wanted is None:
                    if v!=wanted: faults.append(f"{g}/{i}: expected {wanted}, got {v}")
                    continue
                bound=0 if g=="clean" else (2000 if wanted==0 else 8000)
                if abs(v-wanted)>bound: faults.append(f"{g}/{i}: outside original timing bound")
                ref,other=times(g,0),times(g,i)
                expected=Fraction(wanted,1_000_000)
                n,bad,d=clue_frame_errors(ref,other,expected,Fraction(v,1_000_000))
                held+=n; wrong+=bad
                if which in ("cutfade","reuse"):
                    raw_slot=order.index(i)+1
                    rival=dict(x.split("=",1) for x in row["rivals"].split(";") if x!="-").get(str(raw_slot),"").split(":")
                    if len(rival)!=7 or abs(int(rival[0])-int(rival[2]))<250_000 or not float(rival[1])-float(rival[3])>=.065:
                        faults.append(f"{g}/{i}: missing the competing offset or frame witness")
                period=other[1]-other[0]
                if any(clue_frame_errors(ref,other,expected,expected+sign*period)!=(n,n,1) for sign in (-1,1)):
                    raise ValueError("Independent +1/-1 source-frame controls were not caught")
                print(f"CLUE_TRUTH arm={which} group={g} slot={i} wantedUs={wanted} gotUs={v} "
                      f"heldout={n} wrong={bad} worstFrames={d} plusMinusOneRejected=true",flush=True)
                if bad and which!="baseline": faults.append(f"{g}/{i}: {bad}/{n} held-out instants select a wrong frame")
            row["heldoutN"]=held; row["wrongN"]=wrong
            result.append(row)
        groups={"first":["3","0","1","2","clean","edit","wide"],"warm":["3","3"],"six":["3"],
                "mainControls":["3","1","2","clean","edit","wide"],"mixed":["0"],
                "cutMain":["3","1","2","edit","wide"],"cleanOnly":["clean"]}[kind]
        if [r["group"] for r in result]!=groups or len({r["pid"] for r in result})!=1:
            raise ValueError("Missing a fixture group or not in one test process")
        pid=result[0]["pid"]
        if pid in seen_pid: raise ValueError("Cold processes were reused")
        seen_pid.add(pid)
        return result,faults
    extension=os.environ.get("GA_CLUE_EXTENSION")=="on"
    test_fades=os.environ.get("GA_CLUE_CUT_FADE")=="on"
    test_reuse=os.environ.get("GA_CLUE_REUSE")=="on"
    if test_reuse and not (extension and test_fades): raise ValueError("P74 requires frozen cut/fade checks")
    candidate="reuse" if test_reuse else "cutfade" if test_fades else "adaptive" if extension else "clue"
    def first(which):
        if not extension: return arm(which,"first")
        main,main_errors=arm(which,"cutMain" if test_fades else "mainControls")
        mixed,mixed_errors=arm(which,"mixed")
        if test_fades:
            clean_rows,clean_errors=arm(which,"cleanOnly")
            main+=clean_rows;main_errors+=clean_errors
            print(f"CUT_FADE_COLD arm={which} mainMs={int(main[0]['wallNs'])/1e6:.3f} "
                  f"mixedMs={int(mixed[0]['wallNs'])/1e6:.3f} cleanMs={int(clean_rows[0]['wallNs'])/1e6:.3f} "
                  f"pids={main[0]['pid']},{mixed[0]['pid']},{clean_rows[0]['pid']}",flush=True)
        print(f"EXTENSION_COLD arm={which} mainMs={int(main[0]['wallNs'])/1e6:.2f} "
              f"mixedMs={int(mixed[0]['wallNs'])/1e6:.2f} mixedUs={mixed[0]['offsetUs']} "
              f"pids={main[0]['pid']},{mixed[0]['pid']}",flush=True)
        return main+mixed,main_errors+mixed_errors
    if trace_preroll:
        if not test_reuse: raise ValueError("Overlap trace must use the frozen P74 native reader")
        # Compare the observer against the actual P74 source on the very same generated bytes.
        # A previous job cannot establish identity of a regenerated file if it did not log its hash.
        small=["reference.mp4","shift-27s.mp4"]
        def file_hashes():
            result=[]
            for name in small:
                with (scratch/"small"/name).open("rb") as f: result.append(hashlib.file_digest(f,"sha256").hexdigest())
            return result
        hashes=file_hashes()
        observed=stage_preroll_trace(body)
        if (hashlib.sha256(body.encode()).hexdigest(),hashlib.sha256(observed.encode()).hexdigest())!=(
                "0128cb328a1291288e21599eb8f5026ea666dd260e8c584516f8b8266aa841e7",
                "0ae8ba15772e3ec3efef7999ce3fe39ee6295aa30367cf311391d418025f674c"):
            raise ValueError("Refuse to compare anything but the exact archived Kotlin test programs")
        control,control_faults=arm("reuse","first",proof="exact")
        if control_faults or (sum(r["heldoutN"] for r in control),sum(r["wrongN"] for r in control))!=(1548,0):
            raise ValueError("Frozen P74 control did not qualify on these inputs: "+repr(control_faults))
        kt.write_text(observed,encoding="utf-8")
        print("PREROLL_STAGED original="+hashlib.sha256(body.encode()).hexdigest()+
              " observed="+hashlib.sha256(observed.encode()).hexdigest()+" smallSha256="+",".join(hashes),flush=True)
        rows,faults=arm("reuse","first",proof="exact")
        if faults or (sum(r["heldoutN"] for r in rows),sum(r["wrongN"] for r in rows))!=(1548,0):
            raise ValueError("Incomplete or changed P74 evidence: "+repr(faults))
        keys=("group","evidence","offsetUs","reasons","windows","trials","rivals","reads","decoded","scored","packets")
        def receipts(records): return sorted(tuple(r[k] for k in keys) for r in records)
        count=sum(len(r["evidence"].split(";")) for r in rows)
        if file_hashes()!=hashes or receipts(control)!=receipts(rows) or count!=26:
            raise ValueError("The trace changed P74 evidence or the underlying generated fixture changed")
        print("PREROLL_SAME_INPUT groups=7 files=26 exact=true decisionsIdentical=true",flush=True)
        report_preroll_trace(scratch/"preroll-trace",rows,truth)
        print("PREROLL_DONE cases=10 rejections=9 wrong=0 heldout=1548 traceOnly=true speedMeasured=false",flush=True)
        return
    first_base,bad_b=first("baseline")
    if test_reuse and bad_b: raise ValueError("Unqualified eight-second control: "+repr(bad_b))
    if extension and not test_reuse:
        prior,prior_faults=first("clue")
        if sorted(prior_faults)!=["0/1: expected 20000, got None","0/2: expected -20000, got None"]:
            raise ValueError("Did not reproduce both archived P71 misses with the frozen judge: "+repr(prior_faults))
    if extension and first_base[-1]["offsetUs"]!="12500,-20833,null,null,null":
        raise ValueError("Original mixed-control answers changed")
    def p72_faults(kind):
        missed={"mixed":[("0",1,20000),("0",2,-20000)],"cleanOnly":[("clean",1,500000),("clean",2,250000),
                ("clean",4,1000000),("clean",5,1500000)],"six":[]}
        rows=sum(missed.values(),[]) if kind=="all" else missed[kind]
        return sorted(f"{g}/{i}: expected {w}, got None" for g,i,w in rows)
    if test_reuse:
        first_previous,previous_errors=first("cutfade")
        if previous_errors: raise ValueError("Frozen P73 failed before the candidate: "+repr(previous_errors))
    elif test_fades:
        first_previous,previous_errors=first("adaptive")
        if sorted(previous_errors)!=p72_faults("all"): raise ValueError("Frozen P72 did not reproduce exactly its six misses: "+repr(previous_errors))
    first_clue,bad_c=first(candidate)
    old,new=[int(first_base[0]["wallNs"])],[int(first_clue[0]["wallNs"])]
    print(f"CLUE_FIRST baselineMs={old[0]/1e6:.2f} candidateMs={new[0]/1e6:.2f} "
          f"candidateFaults={len(bad_c)} controlFaults={len(bad_b)}",flush=True)
    if test_fades:
        challenges=gradle([suite+".sharedFadeTimingAndVetoChallenges"],env)
        key="CUT_FADE_CHALLENGE rawMixedCadence=true shapeVeto=true duplicateVeto=true missingRegionVeto=true insufficientCutsVeto=true driftVeto=true"
        if challenges.get("tests")!="1" or key not in (challenges.findtext("system-out") or ""):
            raise ValueError("Missing independently challenged fade controls")
        print(key,flush=True)
    if bad_b or bad_c: raise ValueError("First-pair stop; no sweep: "+"; ".join(bad_b+bad_c))
    if test_fades:
        recovered=sum(r["heldoutN"] for r in first_clue if r["group"] in ("0","clean"))
        if (sum(r["heldoutN"] for r in first_clue),recovered,sum(r["wrongN"] for r in first_clue))!=(1548,864,0):
            raise ValueError("Incomplete independent frame coverage")
        if test_reuse:
            keys=("group","canonical","reasons","lead","windows","reads","packets","decoded","scored","trials","rivals")
            def answers(rows): return {r["group"]:tuple(r[k] for k in keys) for r in rows}
            if answers(first_previous)!=answers(first_clue): raise ValueError("Reader changed a P73 decision or evidence plan")
            # Additional proof-only scans; never count fingerprinting or deliberate mutations as cold timings.
            stock,stock_bad=arm("cutfade","first",proof="exact")
            pool,pool_bad=arm("reuse","first",proof="exact")
            if stock_bad or pool_bad or answers(stock)!=answers(pool) or answers(pool)!=answers(first_clue):
                raise ValueError("Proof scans changed match decisions, coverage or controls")
            def fingerprints(rows):
                receipt={}
                for row in rows:
                    g=row["group"]; pieces=row["evidence"].split(";")
                    if len(pieces)!=len(truth[g])+1 or not all(re.fullmatch(r"\d+=[0-9a-f]{64}",p) for p in pieces):
                        raise ValueError("Missing per-input D/packet/luma/selected-frame fingerprints")
                    for i,p in enumerate(pieces):
                        slot,digest=p.split("=")
                        if int(slot)!=i: raise ValueError("Unbound input fingerprint")
                        receipt[g,i]=digest
                return receipt
            ref_proof=fingerprints(stock); new_proof=fingerprints(pool)
            if ref_proof!=new_proof: raise ValueError("Per-file native or selected frame evidence diverged")
            mutant,mut_bad=arm("reuse","mixed",proof="mutate-pts")
            mutated=fingerprints(mutant)
            if mut_bad or answers(mutant)!={"0":answers(pool)["0"]} or any(ref_proof[k]==v for k,v in mutated.items()):
                raise ValueError("The independent evidence check missed a changed decoded timestamp")
            print(f"READER_PROOF files={len(ref_proof)} exact=true alteredPtsDetected={len(mutated)}",flush=True)
        for g,answers in truth.items():
            names=([f"hd/{s}.mp4" for s in clean] if g=="clean" else
                   ["hd/reference.mp4","hd/edited-offsets.mp4"] if g=="edit" else
                   ["small/reference.mp4","small/shift-27s.mp4"] if g=="wide" else
                   [f"hd/editmix-{g}-{i}.mp4" for i in range(len(answers)+1)])
            order=[0,3,5,1,4,2] if len(names)==6 else list(range(len(names)))
            for dest,i in enumerate(order):
                original=scratch/names[i]
                # The frozen native reader validates dimensions using the hd/ or small/ prefix.
                # Hide the file identity, not the input format. Hard links keep identical bytes.
                aliases=original.parent/"p73-blind"
                aliases.mkdir(exist_ok=True)
                alias=aliases/f"{g}-{dest}.mp4"
                os.link(original,alias)
                if not os.path.samefile(original,alias): raise ValueError("Blind input bytes not preserved")
        blinded,blind_faults=arm(candidate,"first",blind=True)
        if blind_faults or {r["group"]:r["canonical"] for r in blinded}!={r["group"]:r["canonical"] for r in first_clue}:
            raise ValueError("Blind alias and slot-order control failed: "+repr(blind_faults))
        print("CUT_FADE_IDENTITY heldout=1548 recovered=864 wrong=0 blindOrderSame=true",flush=True)
        methods=("baseline","cutfade","reuse") if test_reuse else ("baseline","adaptive","cutfade")
        kinds={"six":"3","mixed":"0","cleanOnly":"clean"}
        firsts=dict(zip(methods,(first_base,first_previous,first_clue),strict=True))
        samples={(m,k):[int(next(r["wallNs"] for r in firsts[m] if r["group"]==g))] for m in methods for k,g in kinds.items()}
        for pair in range(1,5):
            for k in kinds:
                for m in (methods[::-1] if pair%2 else methods):
                    rows,faults=arm(m,k)
                    expected=p72_faults(k) if m=="adaptive" else []
                    if sorted(faults)!=expected: raise ValueError(f"Cold comparison changed: {m}/{k} "+repr(faults))
                    samples[m,k].append(int(rows[0]["wallNs"]))
        for m in methods:
            rows,faults=arm(m,"warm")
            if faults: raise ValueError("Warm correctness failure: "+repr(faults))
            print(f"CLUE_WARM arm={m} repeatedJvmCacheMs={int(rows[1]['wallNs'])/1e6:.3f}",flush=True)
            for k in kinds:
                v=samples[m,k]
                print(f"CUT_FADE_TIMING arm={m} group={kinds[k]} coldPairs={len(v)} medianMs={median(v)/1e6:.3f} "
                      f"slowestMs={max(v)/1e6:.3f} allMs={','.join(f'{n/1e6:.3f}' for n in v)}",flush=True)
        gain=100*(1-median(samples[candidate,"six"])/median(samples["baseline","six"]))
        if test_reuse:
            saving=(median(samples["cutfade","six"])-median(samples["reuse","six"]))/1e6
            print(f"READER_GATE accuracy=pass target=20 savingPct={gain:.3f} savedVsP73Ms={saving:.3f} device=false",flush=True)
            if saving<=0: raise ValueError("Reader reuse did not improve on P73")
        else: print(f"CUT_FADE_GATE accuracy=pass target=20 savingPct={gain:.3f} device=false",flush=True)
        if gain<20: raise ValueError("Host screen below 20 percent; do not promote on timing")
        return
    for pair in range(1,5):
        for name,store in (((candidate,new),("baseline",old)) if pair%2 else (("baseline",old),(candidate,new))):
            rows,faults=arm(name,"six")
            if faults: raise ValueError("Failed cold pair: "+"; ".join(faults))
            store.append(int(rows[0]["wallNs"]))
    for name in ("baseline",candidate):
        rows,faults=arm(name,"warm")
        if faults: raise ValueError("Warm correctness failure: "+"; ".join(faults))
        print(f"CLUE_WARM arm={name} repeatedJvmCacheMs={int(rows[1]['wallNs'])/1e6:.2f}",flush=True)
    gain=100*(1-median(new)/median(old))
    print(f"CLUE_PAIRED coldProcessPairs=5 storageCache=notFlushed baselineMedianMs={median(old)/1e6:.2f} "
          f"clueMedianMs={median(new)/1e6:.2f} baselineSlowestMs={max(old)/1e6:.2f} "
          f"clueSlowestMs={max(new)/1e6:.2f} savingPct={gain:.2f} device=false",flush=True)
    if gain<20: raise ValueError("Host screen below 20 percent; do not promote on timing")


def frame_event_sources(decoder, service, background, test):
    """Passive observers for one cloud-only build. Do not schedule a frame or replace its surface."""
    def once(body, old, new):
        if body.count(old) != 1:
            raise ValueError("Unexpected frame observer anchor: " + old[:65])
        return body.replace(old, new, 1)
    decoder += """
internal object CloudStackFrameEvents {
    @Volatile var active = false
    class Samples {
        private val data = LongArray(3 * 8192)
        private var size = 0
        private var overflow = 0
        @Synchronized fun record(a: Long, b: Long, c: Long) {
            if (size + 3 > data.size) { overflow++; return }
            data[size++] = a; data[size++] = b; data[size++] = c
        }
        @Synchronized fun take(): Pair<LongArray, Int> = data.copyOf(size) to overflow
    }
    val draws = Samples()
    val releases = Samples()
}
"""
    playback_frame = "            CloudDirectStackProbe.onFrame?.invoke()"
    service = once(service, playback_frame, playback_frame + """
            if (CloudStackFrameEvents.active)
                CloudStackFrameEvents.releases.record(ptsUs, releaseNs, System.nanoTime())""")
    background = once(background, "import androidx.compose.ui.Modifier\n", """import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.drawWithContent
import androidx.compose.ui.platform.LocalView
import com.local.listentomusic.playback.CloudStackFrameEvents
""")
    background = once(background, "    val scrolling = listScrolling?.value ?: false", """    val drawView = LocalView.current
    val observeRecording = remember(drawView) {
        Modifier.drawWithContent {
            if (CloudStackFrameEvents.active) {
                val keyMs = drawView.drawingTime
                val enter = System.nanoTime()
                drawContent()
                CloudStackFrameEvents.draws.record(keyMs, enter, System.nanoTime())
            } else drawContent()
        }
    }
    val scrolling = listScrolling?.value ?: false""")
    background = once(background, "Box(modifier.fillMaxSize().graphicsLayer())",
                      "Box(modifier.fillMaxSize().graphicsLayer().then(observeRecording))")
    test = once(test, "val gpuNs: Long, val swapNs: Long)", "val gpuNs: Long, val swapNs: Long, val adjustedNs: Long)")
    test = once(test, "frame.getMetric(FrameMetrics.SWAP_BUFFERS_DURATION))",
                "frame.getMetric(FrameMetrics.SWAP_BUFFERS_DURATION), frame.getMetric(FrameMetrics.VSYNC_TIMESTAMP))")
    attach = "            window.addOnFrameMetricsAvailableListener(timing, Handler(worker.looper))"
    test = once(test, attach, """            periodNs = (1_000_000_000.0 / requireNotNull(window.decorView.display).refreshRate).toLong()
            CloudStackFrameEvents.active = true
""" + attach)
    test = once(test, "        fun attach() = onMain {", """        private var periodNs = 0L
        private val windows = linkedMapOf<String, Pair<Sample, Sample>>()
        fun mark(name: String, a: Sample, b: Sample) { check(windows.put(name, a to b) == null) }
        private fun dumpEvents() {
            fun emit(kind: String, rows: List<String>, overflow: Int = 0) {
                Log.i(tag, "STACK_FE_COUNT kind=$kind size=${rows.size} overflow=$overflow")
                rows.chunked(12).forEachIndexed { index, batch ->
                    Log.i(tag, "STACK_FE_ROWS kind=$kind seq=$index data=${batch.joinToString(";")}")
                }
            }
            Log.i(tag, "STACK_FE_CLOCK periodNs=$periodNs")
            for ((name, pair) in windows) {
                val (a,b) = pair
                Log.i(tag, "STACK_FE_RANGE phase=$name start=${a.nanos} end=${b.nanos} " +
                    "lost=${b.counts.missing-a.counts.missing}")
            }
            for ((kind, values) in listOf("draw" to CloudStackFrameEvents.draws, "video" to CloudStackFrameEvents.releases)) {
                val (data, overflow) = values.take()
                emit(kind, (data.indices step 3).map { "${data[it]},${data[it+1]},${data[it+2]}" }, overflow)
            }
            val all = synchronized(metricsLock) { uiTimings.toList() }
            emit("ui", all.map { "${it.startNs},${it.adjustedNs},${it.budgetNs},${it.totalNs},${it.drawNs},${it.gpuNs}" },
                 if (all.size >= 8000) 1 else 0)
            Log.i(tag, "STACK_FE_END")
        }
        fun attach() = onMain {""")
    for anchor, marks in [
            ("val scanEnd = stats.snapshot()", 'stats.mark("idle", idleStart, scanStart)\n                    stats.mark("scan", scanStart, scanEnd)'),
            ("val postEnd = stats.snapshot()", 'stats.mark("post", postStart, postEnd)'),
            ("val settledEnd = stats.snapshot()", 'stats.mark("settled", postEnd, settledEnd)')]:
        test = once(test, anchor, anchor + "\n                    " + marks)
    remove = "                    window.removeOnFrameMetricsAvailableListener(timing)"
    test = once(test, remove, remove + "\n                    CloudStackFrameEvents.active = false")
    stop = "            } finally { worker.quitSafely() }"
    test = once(test, stop, """            } finally {
                CloudStackFrameEvents.active = false
                worker.quitSafely()
                worker.join(2000)
                check(!worker.isAlive) { "Frame event handler did not drain" }
                dumpEvents()
            }""")
    return decoder, service, background, test


def frame_events_stage(scratch):
    if (os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("GA_PROBE_MODE") != "direct-avc-stack-uri"
            or not scratch.resolve().is_relative_to(Path(os.environ["RUNNER_TEMP"]).resolve())):
        raise ValueError("Frame observer is restricted to the hosted selected-file fixture")
    src = Path(os.environ["GITHUB_WORKSPACE"]) / "greater-art-source/greater-art/app/src"
    main = src / "main/java/com/local/listentomusic"
    files = (main/"playback/StackPictureAlign.kt", main/"playback/PlaybackService.kt",
             main/"ui/components/AppBackground.kt", src/"androidTest/java/com/local/listentomusic/playback/CloudDirectAvcStackTest.kt")
    bodies = frame_event_sources(*(p.read_text(encoding="utf-8") for p in files))
    for path, body in zip(files, bodies, strict=True):
        path.write_text(body, encoding="utf-8")


def frame_events_report(lines):
    """Join on Android's drawing vsync, not on the possibly late callback arrival or frame finish."""
    payload = {"draw": [], "video": [], "ui": []}
    declared, windows, period = {}, {}, []
    chunks = dict.fromkeys(payload, 0)
    for line in lines:
        if not line.startswith("STACK_FE_"):
            continue
        mark, *parts = line.split()
        fields = dict(word.split("=", 1) for word in parts)
        if mark == "STACK_FE_CLOCK":
            period.append(int(fields["periodNs"]))
        elif mark == "STACK_FE_RANGE":
            name = fields["phase"]
            if name in windows or name not in ("idle", "scan", "post", "settled"):
                raise ValueError("Unknown or repeated frame-event phase")
            windows[name] = tuple(int(fields[k]) for k in ("start", "end", "lost"))
        elif mark == "STACK_FE_COUNT":
            kind = fields["kind"]
            if kind not in payload or kind in declared or int(fields["overflow"]):
                raise ValueError("Frame event stream is duplicate, unknown, or capped")
            declared[kind] = int(fields["size"])
        elif mark == "STACK_FE_ROWS":
            kind = fields["kind"]
            if kind not in declared or int(fields["seq"]) != chunks[kind]:
                raise ValueError("Missing or duplicate frame-event chunk")
            chunks[kind] += 1
            batch = [tuple(map(int, row.split(","))) for row in fields["data"].split(";")]
            if not 1 <= len(batch) <= 12 or any(len(row) != (6 if kind == "ui" else 3) for row in batch):
                raise ValueError("Incomplete frame-event payload")
            payload[kind].extend(batch)
    if (lines.count("STACK_FE_END") != 1 or len(period) != 1 or not 4_000_000 <= period[0] <= 43_000_000 or
            any(declared.get(k) != len(v) or not v for k,v in payload.items())):
        raise ValueError("Incomplete frame events or no display clock")
    mandatory = ("idle","scan","post","settled")
    if list(windows) != list(mandatory[:len(windows)]) or not windows:
        raise ValueError("Missing scan phase boundaries")
    ui = sorted(payload["ui"])
    keys = {}
    for i,(start,adj,budget,total,draw,gpu) in enumerate(ui):
        if min(start,adj,budget) <= 0 or total < 0 or adj < start:
            raise ValueError("Unavailable or invalid FrameMetrics clock")
        keys.setdefault(adj//1_000_000, []).append(i)
    adj_sorted = sorted((u[1],i) for i,u in enumerate(ui))
    ticks = [k for k,_ in adj_sorted]
    bg, releases, errors, unknown, far = {}, set(), [], [], []
    for key,enter,exit_ns in payload["draw"]:
        candidates = keys.get(key, ())
        if exit_ns < enter:
            raise ValueError("Inverted drawing interval")
        if len(candidates) == 1:
            i = candidates[0]
            start,adj,_,total,*_ = ui[i]
            if adj-1_000_000 <= enter <= exit_ns <= start+total+1_000_000:
                bg.setdefault(i, []).append(exit_ns-enter)
                continue
        errors.append(enter)
    for _,target,cb in payload["video"]:
        if target <= 0 or abs(target-cb) > 2_000_000_000:
            unknown.append(cb)
            continue
        k = bisect_right(ticks,target)
        nearby = sorted(set(ticks[max(0,k-1):k+1]), key=lambda v: abs(v-target))
        if (not nearby or abs(nearby[0]-target)*2 > period[0] or
                (len(nearby)>1 and abs(nearby[0]-target)==abs(nearby[1]-target)) or
                len(keys[nearby[0]//1_000_000]) != 1):
            far.append(target)
        else:
            releases.add(keys[nearby[0]//1_000_000][0])
    def pct(values, percent):
        return sorted(values)[(len(values)*percent+99)//100-1] if values else None
    previous = 0
    for name,(a,b,lost) in windows.items():
        if not 0 < a < b or a < previous or lost < 0:
            raise ValueError("Invalid or overlapping measured phases")
        previous = b
        ix = [i for i,u in enumerate(ui) if a <= u[0] < b]
        counts = [sum(a <= t < b for t in seq) for seq in (errors,unknown,far)]
        matched = sum(len(bg.get(i,())) for i in ix)
        draw_coverage = matched/(counts[0]+matched) if matched+counts[0] else 0
        usable = len(ix)>=12 and not lost and draw_coverage>=0.90
        cells = {}
        for painted in (False,True):
            for scheduled in (False,True):
                cell = [i for i in ix if (i in bg)==painted and (i in releases)==scheduled]
                diffs = [ui[i][3]-ui[i][2] for i in cell]
                cells[f"{int(painted)}{int(scheduled)}"] = [len(cell),sum(n>=0 for n in diffs),
                                                            pct(diffs,50),pct(diffs,95)]
        # Compare only inside the same phase, release group and nominal deadline in refresh periods.
        strata = {}
        for i in ix:
            key = (round(ui[i][2]/period[0]), i in releases)
            strata.setdefault(key,[[],[]])[int(i in bg)].append(ui[i][3]-ui[i][2])
        contrasts = {f"{k[0]}T_release{int(k[1])}":[len(no),len(yes),pct(yes,50)-pct(no,50)]
                     for k,(no,yes) in strata.items() if usable and min(len(no),len(yes))>=8}
        costs = [cost for i in ix for cost in bg.get(i,())]
        print("STACK_EVENT_RESULT",json.dumps(dict(phase=name,frames=len(ix),periodNs=period[0],lost=lost,
              drawJoined=matched,drawUnmatched=counts[0],releasesUnknown=counts[1],releasesOutside=counts[2],
              usable=usable,cells=cells,drawCpuWallP95Ns=pct(costs,95),pairedMedianDiffNs=contrasts),
              sort_keys=True,separators=(",",":")))
    if list(windows) != list(mandatory):
        raise ValueError("Only partial phases; the original UI acceptance did not finish")


def cold_cost_report(lines):
    seed = [i for i,line in enumerate(lines) if line.startswith("STACK_FADE_SEED ")]
    scans = [i for i,line in enumerate(lines) if line.startswith("STACK_AVC_SCAN ")]
    if len(seed) != 1 or len(scans) != 1 or seed[0] >= scans[0]:
        raise ValueError("No unique live cold-scan interval")
    def fields(line):
        return dict(t.split("=",1) for t in line.split()[1:])
    segment = [l for l in lines[seed[0]+1:scans[0]] if l.startswith(
        ("STACK_COST_CLOCK ", "STACK_URI_SOURCE ", "STACK_COST_STAGE "))]
    if [l.split()[0] for l in segment] != ["STACK_COST_CLOCK","STACK_URI_SOURCE","STACK_COST_STAGE"]*6:
        raise ValueError("Incomplete or unordered six-file JNI clocks and scored pictures")
    scan = fields(lines[scans[0]])
    if scan.get("timeout") != "false" or scan.get("completed") != "5" or scan.get("failures") != "-" or not 0<int(scan["scanMs"])<=45000:
        raise ValueError("Cold Quick lost a comparison or hit its original deadline")
    last = 0
    values = []
    for i in range(6):
        c, source, s = map(fields,segment[3*i:3*i+3])
        start, end, cpu, wait, margin = (int(c[k]) for k in ("start","end","cpuMs","waitNs","boundNs"))
        wall, cpu = end-start, cpu*1_000_000
        outer, seek, demux, decode, grid, shape = (int(s[k]) for k in (
            "outerNs","seekNs","demuxNs","decodeNs","gridNs","shapeNs"))
        p, g = (744,720) if i==0 else (882,864)
        if (int(c["tid"])<=0 or start<=last or not 0<cpu<=wall+2_000_000 or not 0<wall<=outer or
                margin<0 or wait < -1 or (wait>=0 and wait+cpu>wall+margin+2_000_000) or c["ok"]!="true" or c["nice"]!="5" or
                int(s["slot"])!=i or [int(s[k]) for k in ("packets","outputs","grids")] != [p,p,g] or
                s["hash"]!=P56_FADE_HASHES[i] or
                source != dict(index=str(i),scope="app-media",packets=str(p),frames=str(g)) or
                min(seek,demux,decode,grid,shape)<0 or not 0<seek+demux+decode+grid<=wall+2_000_000 or shape>outer):
            raise ValueError("Wrong source, fingerprint, clock or stage for slot "+str(i))
        last=end
        values.append((wall,cpu,wait,outer,seek,demux,decode,grid,shape,margin))
    sums=[sum(v) for v in zip(*values)]
    if sums[3]>int(scan["scanMs"])*1_000_000+2_000_000:
        raise ValueError("Declared reader time exceeds the serial cold scan")
    review=[fields(l) for l in lines[scans[0]+1:] if l.startswith("STACK_COST_REVIEW ")]
    if len(review)!=1 or review[0]["proposedUs"]!="132,24225,-17676,null,null" or not int(scan["scanMs"])<=int(review[0]["tapToReviewMs"])<=45000:
        raise ValueError("Review was not reached with all correct offsets before the original deadline")
    # Kernel run-queue accounting can be disabled or unreadable in a guest. Do not turn that into zero wait.
    wait = sums[2] if all(v[2]>=0 for v in values) and sums[2]>0 else -1
    print(f"STACK_COST_TOTAL files=6 scanMs={scan['scanMs']} tapToReviewMs={review[0]['tapToReviewMs']} " +
          " ".join(f"{k}Ns={v}" for k,v in zip(("jni","cpu","runQueue","outer","seek","demux","decode","grid","shape","clockBound"),
                   (sums[0],sums[1],wait,*sums[3:]),strict=True))+" packets=5154 outputs=5154 grids=5040", flush=True)
    return values


def verify_direct_stack(log):
    lines = log.read_text(encoding="utf-8").splitlines()
    if os.environ.get("GA_PROBE_MODE") == "direct-avc-stack-edge-observer":
        verify_boundary(lines, arms=(("edge", 69250),), require_counter_health=True)
        return
    if os.environ.get("GA_PROBE_MODE") == "direct-avc-stack-boundary":
        verify_boundary(lines)
        return
    if os.environ.get("GA_PROBE_MODE") == "direct-avc-stack-uri-review":
        if [line for line in lines if line.startswith("STACK_URI_PREPARED ")] != [
                "STACK_URI_PREPARED sources=6 beforeActivity=true duringPlaybackDecodes=0 coldTimingEligible=false"] or [
                line for line in lines if line.startswith("STACK_URI_VISIBLE ")] != [
                f"STACK_URI_VISIBLE slot={i} verified=true" for i in range(1, 6)]:
            raise ValueError("No complete prepared-evidence user-scroll receipt")
        verify_uri_records(lines)
        verify_prepared_review(lines)
        return
    if os.environ.get("GA_PROBE_MODE") == "direct-avc-stack-uri":
        verify_uri_records(lines)
    if os.environ.get("GA_PROBE_MODE") in ("direct-avc-stack-soft-match", "direct-avc-stack-uri"):
        verify_stack_fades(lines)
        return
    if os.environ.get("GA_PROBE_MODE") != "direct-avc-stack-cut-bounds":
        stack_ui_receipts(lines)
        return
    _, video_ok, apply_ok = stack_ui_receipts(lines, cut_bounds=True)
    seed = "STACK_CUT_SEED us=null,60000,-60000,125000,null,null"
    if [line for line in lines if line.startswith("STACK_CUT_SEED ")] != [seed]:
        raise ValueError("Missing or duplicate six-slot Stack starting state")
    # Logcat also retains the preceding smoke-test process. Check those three
    # results separately; only results from the seeded live scan belong to Review.
    start = lines.index(seed)
    end = next(i for i, line in enumerate(lines) if line.startswith("STACK_AVC_SCAN "))
    def cuts(part):
        return [dict(token.split("=", 1) for token in line.split()[1:])
                for line in part if line.startswith("STACK_CUT ")]
    smoke = cuts(lines[:start])
    if (start >= end or cuts(lines[end:]) or
            sorted((r["original"], r["us"], r["status"]) for r in smoke) != [
                ("500000", "500000", "original-cadence"), ("null", "null", "original-rejection"),
                ("null", "null", "original-rejection")]):
        raise ValueError("Missing smoke controls or picture result outside the live scan")
    fits = cuts(lines[start + 1:end])
    expected = [("0", "0", "original-cadence"), ("4500", "0", "bounded"),
                ("null", "null", "original-rejection"), ("29500", "20833", "bounded"),
                ("-12500", "-20833", "bounded")]
    if ([(r["original"], r["us"], r["status"]) for r in fits] != expected or
            any(r["cuts"] != "31,34,32" for r in fits if r["status"] == "bounded")):
        raise ValueError("Missing actual original proposals, P53 cut witnesses, or manual starting values")
    windows = [dict(token.split("=", 1) for token in l.split()[1:]) for l in lines if l.startswith("STACK_JANK_WINDOW ")]
    if ([w["phase"] for w in windows] != ["idle", "scan", "post", "settled"] or
            any(not 0 <= int(w["late"]) <= int(w["frames"]) or int(w["frames"]) < 12 for w in windows)):
        raise ValueError("Incomplete intended-vsync measurement")
    quiet = all(int(w["frames"]) >= 90 and 10 * int(w["late"]) <= int(w["frames"]) and
                int(w["overrunP50Ns"]) <= 0 for w in windows)
    print(f"STACK_CUT_UI reviewAndApply=true exactHashes=6 unrelatedKept=true "
          f"videoSteady={video_ok} applyRecovery={apply_ok} quietUi={quiet}", flush=True)
    if not (video_ok and apply_ok and quiet):
        raise ValueError("Stack offsets and Apply passed; hosted playback or UI smoothness gate did not")


def verify_stack_stale_review(log):
    blocks = log.read_text(encoding="utf-8").split("STACK_REVIEW_ARM ")
    if len(blocks) != 4:
        raise ValueError("Need the paths-only challenge and both guarded real Review cases")
    seen = set()
    interrupted_scans = []
    for arm, block in zip(("paths-only-source", "guarded-source", "guarded-primary"), blocks[1:], strict=True):
        marker, *lines = block.splitlines()

        def read(label):
            record, = [dict(part.split("=", 1) for part in line.split()[1:])
                       for line in lines if line.startswith(label + " ")]
            return record

        proof = read("STACK_STALE_SCAN")
        scan = read("STACK_AVC_SCAN")
        video = read("STACK_AVC_VIDEO")
        tested = read("STACK_STALE_ACTION")
        pid = proof["pid"]
        if marker != f"arm={arm} pid={pid}" or pid in seen:
            raise ValueError("Stale Review cases require distinct app processes")
        seen.add(pid)
        if (any(proof.get(key) != value for key, value in {
                "source": "1920x1080", "voices": "6", "beforeUs": "null,null,null,125000,null,null",
                "proposedUs": "500000,250000,null,1000000,1500000",
                "packets": "5004", "outputs": "5004", "scored": "4896", "evidence": ",".join(P38_STACK_HASHES),
            }.items()) or not 0 < int(proof["scannedMs"]) <= int(proof["tapToReviewMs"]) <= 45_000 or
                scan["scanMs"] != proof["scannedMs"] or scan["timeout"] != "false" or scan["failures"] != "-" or
                scan["completed"] != "5" or int(video["scanPosition"]) <= 0):
            raise ValueError("No exact, live six-file Stack proposal before changing the session")
        if video["scanPause"] != "0":
            interrupted_scans.append(arm)
        old_guard = arm == "paths-only-source"
        source_changed_in_place = arm != "guarded-primary"
        expected = {
            "sameIds": "true", "samePrimary": str(source_changed_in_place).lower(),
            "replacedSource": str(source_changed_in_place).lower(),
            "visibleBeforeStaleClick": str(old_guard).lower(), "entry": "app-button-onClick", "invoked": "true",
            "writes": "1" if old_guard else "0", "matchingWrite": str(old_guard).lower(),
            "applied": str(old_guard).lower(), "source": "1920x1080", "voices": "6",
            "beforeUs": "0,0,0,125000,0,0",
            "afterUs": "0,500000,250000,125000,1000000,1500000" if old_guard else "0,0,0,125000,0,0",
        }
        if (any(tested.get(key) != value for key, value in expected.items()) or
                tested["pendingAtClick"] not in ({"4"} if old_guard else {"0", "4"})):
            raise ValueError(f"Stale Review outcome did not meet the expected challenge for {arm}")
        steady = all(steady_surface_playback(video, phase) for phase in ("idle", "scan"))
        print(f"STACK_STALE_SCREEN arm={arm} reviewVisible={tested['visibleBeforeStaleClick']} "
              f"staleWrites={tested['writes']} tapToReviewMs={proof['tapToReviewMs']} scanVideo={str(steady).lower()}")
    print("STACK_STALE_REVIEW pathsOnlyUnsafe=true sourceGuarded=true primaryGuarded=true")
    if interrupted_scans:
        raise ValueError(f"Playback paused during Quick: {', '.join(interrupted_scans)}")


P56_FADE_HASHES = (
    "4d7711a8956d5ef5e35854e5731d6ee58ff7fe06dfe00e40cd029db0366c16ac",
    "8686638c54dd94af3579fd13fd2d71a8273caf28c50e26948502e98d92764c35",
    "0adfbe5977bb427683e100918ff7c979cb91b5b39b51181d4798a57c054f20b0",
    "50e87a5396308a5df6d712e7afe80c5b39e130d52857c3b3419418d8c36bff6b",
    "e8b8bffe4a2007f6c3cf3b07f2f71dd5a0730c69171671a82241b2de6e32f136",
    "23b1671d88bd0b0f324dec67b34999d258aa1e0a311193e544282b78547bfbe2",
)


def verify_uri_records(lines):
    wanted = [f"STACK_URI_SOURCE index={i} scope=app-media packets={744 if i == 0 else 882} frames={720 if i == 0 else 864}"
              for i in range(6)]
    if [line for line in lines if line.startswith("STACK_URI_SOURCE ")] != wanted:
        raise ValueError("Did not read all six selected Android media descriptors in order")
    control = ("STACK_URI_CONTROLS aliasSame=true duplicateNameDifferent=true sliceExact=true "
               "truncatedRefused=true wrongRangeRefused=true cancelRefused=true pipeRefused=true expiredRefused=true missingRefused=true")
    if [line for line in lines if line.startswith("STACK_URI_CONTROLS ")] != [control]:
        raise ValueError("Missing or failed Android descriptor boundary controls")
    print("STACK_URI_ACCEPT sources=6 exactRanges=true refusalControls=true shellSource=false", flush=True)


def verify_boundary(lines, arms=(("middle",29000),("edge",69250)), require_counter_health=False):
    before = "null,60000,-60000,null,125000,-75000"
    after = "null,132,24225,-17676,125000,-75000"
    gates, processes = [], set()
    def rows(tag, arm):
        parsed = [dict(word.split("=", 1) for word in s.split()[1:]) for s in lines if s.startswith(tag + " ")]
        return [r for r in parsed if r["arm"] == arm]
    for arm, target in arms:
        start, = rows("STACK_BOUNDARY_BEGIN", arm)
        end, = rows("STACK_BOUNDARY_END", arm)
        points = rows("STACK_BOUNDARY_SAMPLE", arm)
        if [int(s["mark"]) for s in points] != [0,250,1000,3000,5000,6500,8000]:
            raise ValueError(f"{arm}: missing ordered sampling windows")
        for s in [start, *points]:
            if (len(s["play"]) != 6 or not set(s["play"]) <= {"0","1"} or
                any(len(s[k].split(",")) != 6 for k in ("states","positions","offsets"))):
                raise ValueError(f"{arm}: missing per-track evidence")
        pos = int(start["pos"])
        if (start["pid"] in processes or int(start["target"]) != target or start["duration"] != "72000" or
            start["commits"] != "1" or not 0 <= int(start["tapToCommand"]) <= 5000 or start["offsets"] != before or
            start["proposal"] != "132,24225,-17676,null,null" or start["evidence"].split(",") != list(P56_FADE_HASHES) or
            start["play"] != "111111" or start["states"] != "3,3,3,3,3,3" or start["running"] != "6" or
            start["gate"] != "false" or start["quality"] != "true" or start["faults"] != "false" or start["primary"] != "0" or
            not (28000 <= pos <= 34500 if arm == "middle" else 68500 <= pos <= 71500)):
            raise ValueError(f"{arm}: wrong inputs, test position, starting state, or touchscreen Apply")
        processes.add(start["pid"])
        if (end["touch"] != "android" or int(end["samples"]) < 24 or
            any(not 0 <= int(s["measured"])-int(s["mark"]) <= 500 for s in points) or
            int(points[-1]["native"]) <= int(start["native"])):
            raise ValueError(f"{arm}: missing native frames or a late measurement, cannot compare")
        wrapped = int(end["wrapSamples"])
        event_wrap = end["wraps"] != "-"
        loop_ok = (wrapped == 0 and not event_wrap) if arm == "middle" else bool(wrapped or event_wrap)
        t5, t8 = points[4], points[-1]
        if require_counter_health and (end.get("counterRegressed") != "false" or int(end["epochs"]) < 1 or
                start.get("decoder") != "true" or int(end["nullCounters"]) < 0):
            raise ValueError(f"{arm}: native decoder counter evidence is invalid")
        offsets_ok = end["offsetErrors"] == "0" and end["ownerApplied"] == "true" and all(s["offsets"] == after for s in points)
        full = lambda s: (s["play"] == "111111" and s["running"] == "6" and s["gate"] == "false" and
                          s["states"] == "3,3,3,3,3,3" and s["primary"] == "0" and s["faults"] == "false" and s["quality"] == "true")
        frame, recovery = int(end["firstFrameMs"]), int(end["allMotionMs"])
        ok = loop_ok and offsets_ok and full(t5) and full(t8) and 0 <= frame <= recovery <= 3000
        gates.append(ok)
        print(f"STACK_BOUNDARY_RESULT arm={arm} atMs={pos} firstRenderedMs={frame} allMotionMs={recovery} "
              f"offsetsKept={offsets_ok} at5s={t5['play']}/{t5['running']} gate5s={t5['gate']} "
              f"at8s={t8['play']}/{t8['running']} wrapSamples={wrapped} eventWrap={event_wrap} "
              f"rendered={int(t8['native'])-int(start['native'])} dropped={int(t8['dropped'])-int(start['dropped'])} passed={ok}", flush=True)
    if not all(gates):
        raise ValueError("At least one real Apply missed the recovery, offsets, or continued-playback gate")


def verify_prepared_review(lines):
    # This is a separate control. Never feed cached measurements to the cold Quick grader.
    def row(label):
        record, = (line.split()[1:] for line in lines if line.startswith(label + " "))
        return dict(field.split("=", 1) for field in record)
    review, receipt, post, scan = map(row, ("STACK_FADE_REVIEW", "STACK_AVC_RECEIPT", "STACK_AVC_POST", "STACK_AVC_SCAN"))
    proposed = "132,24225,-17676,null,null"
    if review != {"checkedRows":"5","proposals":proposed,"before":"null,60000,-60000,null,125000,-75000"}:
        raise ValueError("The five visible timing rows did not match their starting offsets")
    expected = {"view":"MainActivity","notesScope":"generated","owner":"BACKGROUND","source":"1920x1080","voices":"6",
                "nativeNs":"0", "packets":"5154","outputs":"5154","scored":"5040",
                "proposedUs":proposed,"appliedUs":"null,132,24225,-17676,125000,-75000",
                "evidence":",".join(P56_FADE_HASHES)}
    if any(receipt.get(k) != v for k,v in expected.items()) or scan["completed"] != "5" or scan["failures"] != "-" or scan["timeout"] != "false":
        raise ValueError("Prepared Review used different pictures, produced wrong offsets, or changed a rejected slot")
    recovered = int(receipt["applyToMotionMs"])
    if (not 0 < recovered <= 3000 or not 0 <= int(post["applyMs"]) - recovered <= 1000 or
            int(post["applyPause"]) > 1 or int(post["applyPosition"]) < -120 or int(post["postRendered"]) <= 0):
        raise ValueError("The physical Apply tap did not restore actual Stack video motion")
    print(f"STACK_URI_REVIEW_ACCEPT checkedRows=5 identicalHashes=6 accepted=3 kept=2 applyToMotionMs={recovered} "
          "coldScanOrSmoothnessPass=false", flush=True)


def verify_stack_fades(lines):
    _, video_ok, apply_ok = stack_ui_receipts(lines, fades=True)
    def records(label, section):
        return [dict(field.split("=", 1) for field in line.split()[1:]) for line in section if line.startswith(label + " ")]
    seed, = records("STACK_FADE_SEED", lines)
    original = "null,60000,-60000,null,125000,-75000"
    review, = records("STACK_FADE_REVIEW", lines)
    if (seed["us"] != original or not 29.9 < float(seed["playbackFps"]) < 30.1 or review != {
            "checkedRows": "5", "proposals": "132,24225,-17676,null,null", "before": original}):
        raise ValueError("No exact pre-Apply offsets and visible per-row evidence")
    start, end, shown, done = [next(i for i,line in enumerate(lines) if line.startswith(label + " "))
                               for label in ("STACK_FADE_SEED","STACK_AVC_SCAN","STACK_FADE_REVIEW","STACK_AVC_RECEIPT")]
    if not start < end < shown < done or records("STACK_FADE", lines[end:]):
        raise ValueError("Fade receipts are not from the live tap-to-Review interval")
    cols = ("original", "us", "reason")
    smoke = sorted(tuple(r[c] for c in cols) for r in records("STACK_FADE", lines[:start]))
    if smoke != [("500000","500000","hard-original-cadence"), ("null","null","hard-original-rejection"),
                 ("null","null","hard-original-rejection")]:
        raise ValueError("Missing unchanged smoke controls or stray estimates")
    fits = records("STACK_FADE", lines[start+1:end])
    wanted = [("0","132","gradual"), ("25000","24225","gradual"), ("-16500","-17676","gradual"),
              ("25000","null","soft-shape-conflict"), ("null","null","hard-original-rejection")]
    if ([tuple(r[c] for c in cols) for r in fits] != wanted or
            any(r["hard"] != ("original-rejection" if i == 4 else "unsupported") or int(r["matchNs"]) <= 0 or
                (r["events"] != "10,10,10" or not 0 <= int(r["holdUs"]) <= 6000 if i < 3
                 else r["events"] != "0,0,0" or r["holdUs"] != "-1") for i,r in enumerate(fits))):
        raise ValueError("Bad fade estimate, missing scene evidence, or false acceptance")
    print("STACK_FADE_APPLY reviewAndApply=true exactHashes=6 refusedOffsetsUs=125000,-75000 "
          f"matchingMs={sum(int(r['matchNs']) for r in fits)/1e6:.3f}", flush=True)
    windows, settled_ok = stack_jank_windows(lines, "fade")
    quiet = all(int(w["frames"]) >= 90 and 10 * int(w["late"]) <= int(w["frames"]) and
                int(w["overrunP50Ns"]) <= 0 for w in windows)
    for tag, phases in (("STACK_AVC_VIDEO", ("idle","scan")), ("STACK_AVC_POST", ("post",)), ("STACK_JANK_SETTLED", ("settled",))):
        row, = records(tag, lines)
        for phase in phases:
            video_ok &= int(row[phase+"Rendered"])*1000 >= int(row[phase+"Ms"])*28
    print(f"STACK_FADE_PLAYBACK fullRateVideo={video_ok and settled_ok} applyRecovery={apply_ok} quietUi={quiet}", flush=True)
    if not (video_ok and settled_ok and apply_ok and quiet):
        raise ValueError("Fade accuracy and real Apply passed; full-rate video, Apply recovery or UI smoothness did not")


def stack_ui_receipts(lines, action="apply", cut_bounds=False, fades=False):
    def receipt(label):
        records = [dict(token.split("=", 1) for token in line.split()[1:])
                   for line in lines if line.startswith(label + " ")]
        if len(records) != 1:
            raise ValueError(f"Missing or duplicate Stack UI stage: {label}")
        return records[0]

    result, scan, video, post = (receipt("STACK_AVC_" + label)
                                 for label in ("RECEIPT", "SCAN", "VIDEO", "POST"))
    expected = {
        "view": "MainActivity", "notesScope": "generated", "owner": "BACKGROUND", "source": "1920x1080",
        "voices": "6", "beforeUnmatchedUs": "125000", "packets": "5004", "outputs": "5004", "scored": "4896",
        "proposedUs": "500000,250000,null,1000000,1500000",
        "appliedUs": "null,500000,250000,125000,1000000,1500000" if action == "apply"
                     else "null,null,null,125000,null,null",
        "evidence": ",".join(P38_STACK_HASHES),
    }
    if cut_bounds:
        assert action == "apply"
        expected.update(packets="6324", outputs="6324", scored="5760",
                        proposedUs="0,0,null,20833,-20833", appliedUs="null,0,0,125000,20833,-20833",
                        evidence=",".join(P52_HASHES[i] for i in (0, 1, 2, 5, 3, 4)))
    if fades:
        assert action == "apply" and not cut_bounds
        expected.update(packets="5154", outputs="5154", scored="5040", proposedUs="132,24225,-17676,null,null",
                        appliedUs="null,132,24225,-17676,125000,-75000", evidence=",".join(P56_FADE_HASHES))
    if any(result.get(key) != value for key, value in expected.items()):
        raise ValueError("Full six-clip parity, real video, Review, or Apply behavior is missing")
    scanned = int(scan["scanMs"])
    if (scan["timeout"] != "false" or scan["completed"] != "5" or scan["failures"] != "-" or
            int(result["scannedMs"]) != scanned or
            not 0 < scanned <= int(result["tapToReviewMs"]) <= 45_000 or
            not 0 < int(result["nativeNs"]) <= scanned * 1_000_000 or
            not 0 <= int(video["scanMs"]) - scanned <= 1_000):
        raise ValueError("Not all six completed Quick and returned to Review inside the original cap")
    for phase, values in (("idle", video), ("scan", video), ("post", post)):
        if (any(int(values[phase + key]) <= 0 for key in ("Ms", "Position", "Rendered", "Ui"))
                or any(int(values[phase + key]) < 0 for key in ("Dropped", "Missed", "Missing", "Buffer", "Gaps"))
                or int(values[phase + "Missed"]) > int(values[phase + "Ui"])
                or int(values[phase + "Pause"]) < 0):
            raise ValueError(f"Invalid actual Stack playback measurement: {phase}")
    video_ok = all(steady_surface_playback(values, phase) and values[phase + "Pause"] == "0"
                   for phase, values in (("idle", video), ("scan", video), ("post", post)))
    recovery = int(result["applyToMotionMs"])
    if (not 0 < recovery <= 10_000 or not 0 <= int(post["applyMs"]) - recovery <= 1_000 or
            int(post["applyRendered"]) < 0 or int(post["applyPause"]) < 0):
        raise ValueError("Missing actual Apply recovery evidence")
    # Production uses a bounded group start gate. Keep the resync interval
    # separate from uninterrupted scan and settled playback.
    apply_ok = (recovery <= 3_000 and int(post["applyPause"]) <= (1 if action == "apply" else 0) and
                int(post["applyPosition"]) >= -120)
    ui_rates = {phase: int(values[phase + "Missed"]) / int(values[phase + "Ui"])
                for phase, values in (("idle", video), ("scan", video), ("post", post))}
    ui_ok = all(ui_rates[phase] <= ui_rates["idle"] + .10 for phase in ("scan", "post"))
    print(f"STACK_AVC_UI_SCREEN action={action} accuracy=true video={str(video_ok).lower()} "
          f"apply={str(apply_ok).lower()} ui={str(ui_ok).lower()} "
          + " ".join(f"{phase}MissedPct={rate * 100:.2f}" for phase, rate in ui_rates.items()))
    return result["pid"], video_ok, apply_ok


def stack_jank_windows(lines, arm):
    settled, = [dict(token.split("=", 1) for token in line.split()[1:])
                for line in lines if line.startswith("STACK_JANK_SETTLED ")]
    windows = [dict(token.split("=", 1) for token in line.split()[1:])
               for line in lines if line.startswith("STACK_JANK_WINDOW ")]
    if tuple(row["phase"] for row in windows) != ("idle", "scan", "post", "settled"):
        raise ValueError("Require intended-vsync evidence through settled playback in both arms")
    for row in windows:
        phase = row["phase"]
        duration, frames, late, gpu = (int(row[key]) for key in ("durationMs", "frames", "late", "gpuSamples"))
        if not (frames >= 12 and 0 <= late <= frames and 0 <= gpu <= frames and
                int(row["overrunP50Ns"]) <= int(row["overrunP95Ns"]) and int(row["budgetP95Ns"]) > 0 and
                (0 < duration <= 46_000 if phase == "scan" else 4_950 <= duration <= 6_000)):
            raise ValueError(f"Incomparable Stack frame timings: {arm} {phase}")
        print(f"STACK_JANK_METRICS arm={arm} missedPct={100 * late / frames:.2f} "
              + " ".join(f"{key}={value}" for key, value in row.items()))
    return windows, settled["pause"] == "0" and steady_surface_playback(settled, "settled")


def stack_trace_query(pid):
    if not isinstance(pid, int) or pid <= 0:
        raise ValueError("Trace must name the observed Stack process")
    return f"""
WITH windows AS (
  SELECT lower(substr(name, 10)) AS phase, ts, dur
  FROM slice
  WHERE name IN ('GA_STACK_IDLE', 'GA_STACK_SCAN', 'GA_STACK_SETTLED') AND dur > 0
), activity_frames AS (
  SELECT w.phase, a.surface_frame_token AS token,
    MAX(COALESCE(a.jank_type LIKE '%App Deadline Missed%', 0)) AS app,
    MAX(COALESCE(a.jank_type LIKE '%SurfaceFlinger%Deadline Missed%', 0)) AS compositor,
    MAX(COALESCE(a.jank_type LIKE '%Buffer Stuffing%', 0)) AS queue,
    MAX(COALESCE(a.present_type LIKE '%Late Present%', 0)) AS late
  FROM windows w
  JOIN actual_frame_timeline_slice a ON a.ts >= w.ts AND a.ts + a.dur <= w.ts + w.dur
  JOIN process p USING (upid)
  WHERE p.pid = {pid} AND a.dur > 0 AND a.surface_frame_token > 0
    AND a.layer_name GLOB '*MainActivity*' AND a.layer_name NOT GLOB '*SurfaceView*'
  GROUP BY w.phase, a.surface_frame_token
), frame_work AS (
  SELECT w.phase, s.id, s.ts, s.dur, tt.utid,
    CASE WHEN t.tid = p.pid THEN 'UI' ELSE 'RenderThread' END AS role
  FROM windows w
  JOIN slice s ON s.ts >= w.ts AND s.ts + s.dur <= w.ts + w.dur
  JOIN thread_track tt ON s.track_id = tt.id
  JOIN thread t USING (utid)
  JOIN process p USING (upid)
  WHERE p.pid = {pid} AND s.dur > 0
    AND ((t.tid = p.pid AND s.name GLOB 'Choreographer#doFrame*')
      OR (t.name = 'RenderThread' AND s.name GLOB 'DrawFrame*'))
), state_parts AS MATERIALIZED (
  SELECT f.phase, f.id, f.dur, f.role, t.state, f.utid,
    MAX(f.ts, t.ts) AS lo, MIN(f.ts + f.dur, t.ts + t.dur) AS hi,
    MIN(f.ts + f.dur, t.ts + t.dur) - MAX(f.ts, t.ts) AS overlap
  FROM frame_work f
  LEFT JOIN thread_state t ON t.utid = f.utid AND t.dur > 0
    AND t.ts < f.ts + f.dur AND t.ts + t.dur > f.ts
)
SELECT 'window' AS kind, phase, '' AS label, 1 AS samples, dur AS v1, ts AS v2, 0 AS v3, 0 AS v4 FROM windows
UNION ALL
SELECT 'timeline', phase, '', COUNT(*), SUM(app), SUM(compositor), SUM(queue), SUM(late)
  FROM activity_frames GROUP BY phase
UNION ALL
SELECT 'work', phase, role, 1, dur,
  SUM(CASE WHEN state = 'Running' THEN overlap ELSE 0 END),
  SUM(CASE WHEN state IN ('R', 'R+') THEN overlap ELSE 0 END),
  COALESCE(SUM(overlap), 0)
  FROM state_parts GROUP BY phase, id, dur, role
UNION ALL
SELECT 'ready', phase, '', 1, lo, hi, utid, 0
  FROM state_parts WHERE role = 'RenderThread' AND state IN ('R', 'R+')
UNION ALL
SELECT 'thread_group', '', CASE
    WHEN t.utid = 0 OR t.is_idle = 1 OR t.tid = 0 THEN 'idle'
    WHEN p.pid = {pid} AND t.name = 'RenderThread' THEN 'app-render'
    WHEN p.pid = {pid} AND t.tid = p.pid THEN 'app-ui'
    WHEN p.pid = {pid} AND t.name GLOB 'ExoPlayer*' THEN 'app-media'
    WHEN p.pid = {pid} THEN 'app-worker'
    WHEN t.name = 'direct-avc' OR p.name GLOB '*/ga-direct-avc/direct-avc' THEN 'picture-reader'
    WHEN p.name GLOB '*surfaceflinger' OR p.name GLOB '*graphics.composer*' THEN 'guest-display'
    WHEN p.name GLOB 'media*' OR p.name GLOB '*media.c2*' THEN 'guest-media'
    ELSE 'other'
  END, 1, t.utid, 0, 0, 0
  FROM thread t LEFT JOIN process p USING (upid)
UNION ALL
SELECT 'loss', '', name, value, 0, 0, 0, 0
  FROM stats s WHERE value > 0 AND (
    severity = 'data_loss'
    OR name IN ('traced_buf_chunks_overwritten', 'traced_buf_chunks_discarded')
    OR (name = 'ftrace_cpu_overrun_end' AND value > COALESCE(
       (SELECT value FROM stats b WHERE b.name = 'ftrace_cpu_overrun_begin' AND b.idx = s.idx), 0)))
"""


def report_stack_trace(records, frame_windows):
    phases = ("idle", "scan", "settled")
    observed = {row["phase"]: int(row["durationMs"]) for row in frame_windows if row["phase"] in phases}
    for row in records:
        if row["kind"] == "loss":
            print(f"STACK_TRACE_LOSS source={row['label']} value={int(row['samples'])}")
    if any(row["kind"] == "loss" for row in records):
        raise ValueError("Trace lost data; keep only the independent playback evidence")
    for phase in phases:
        bounds, = [row for row in records if row["phase"] == phase and row["kind"] == "window"]
        duration_ms = int(bounds["v1"]) / 1_000_000
        if not (0 < duration_ms <= 46_000 and abs(duration_ms - observed[phase]) <= 1_000):
            raise ValueError(f"Trace did not cover the instrumented {phase} window")
        timeline = [row for row in records if row["phase"] == phase and row["kind"] == "timeline"]
        if timeline:
            row, = timeline
            n, app, compositor, queue, late = (int(row[k]) for k in ("samples", "v1", "v2", "v3", "v4"))
            if n <= 0 or any(not 0 <= v <= n for v in (app, compositor, queue, late)):
                raise ValueError("Invalid FrameTimeline evidence")
            print(f"STACK_TRACE_TIMELINE phase={phase} frames={n} appMiss={app} compositorMiss={compositor} "
                  f"bufferStuffing={queue} latePresent={late}")
        else:
            print(f"STACK_TRACE_TIMELINE phase={phase} available=false")
        for role in ("UI", "RenderThread"):
            parts = [tuple(int(row[f"v{i}"]) for i in range(1, 5)) for row in records
                     if row["phase"] == phase and row["kind"] == "work" and row["label"] == role]
            if (len(parts) < 12 or any(not 0 <= run + ready <= covered <= total
                                       for total, run, ready, covered in parts)):
                raise ValueError(f"Missing comparable {role} slice data during {phase}")
            total_ns, run_ns, ready_ns, known_ns = (sum(values) for values in zip(*parts, strict=True))
            if known_ns < total_ns * .95:
                raise ValueError(f"Scheduler coverage below 95% for {role} during {phase}")
            sorted_wall = sorted(part[0] for part in parts)
            print(f"STACK_TRACE_WORK phase={phase} thread={role} windowsMs={duration_ms:.1f} frames={len(parts)} "
                  f"wallP50Ms={median(sorted_wall) / 1e6:.2f} "
                  f"wallP95Ms={sorted_wall[(len(parts) - 1) * 95 // 100] / 1e6:.2f} "
                  f"runMeanMs={run_ns / len(parts) / 1e6:.2f} readyMeanMs={ready_ns / len(parts) / 1e6:.2f} "
                  f"otherMeanMs={(known_ns - run_ns - ready_ns) / len(parts) / 1e6:.2f} "
                  f"coveragePct={100 * known_ns / total_ns:.2f}")
    print("STACK_TRACE_SCREEN sameProcess=true scheduledSlices=true causalClaim=false")


def stack_schedule_query(records):
    windows = [(int(r["v2"]), int(r["v1"])) for r in records if r["kind"] == "window"]
    lo, hi = min(start for start, _ in windows), max(start + duration for start, duration in windows)
    # One timestamp-bounded scan of the busy scheduler table. Associate owners
    # outside SQL; the multiway range join timed out on the full recording.
    return f"""
SELECT ts AS lo, ts + dur AS hi, cpu, utid
  FROM sched_slice WHERE dur > 0 AND ts < {hi} AND ts + dur > {lo}
"""


def report_stack_guest_waits(records, schedule):
    phases = ("idle", "scan", "settled")
    core_ids = {0, 1, 2}  # The diagnostic guest is started with -cores 3.
    groups = {int(r["v1"]): r["label"] for r in records if r["kind"] == "thread_group"}
    by_core = {}
    for r in schedule:
        cpu, thread = int(r["cpu"]), int(r["utid"])
        group = "idle" if thread == 0 else groups.get(thread, "other")
        by_core.setdefault(cpu, []).append((int(r["lo"]), int(r["hi"]), group, thread))
    for slices in by_core.values():
        slices.sort()
        if any(hi <= lo for lo, hi, _, _ in slices) or any(a[1] > b[0] for a, b in zip(slices, slices[1:])):
            raise ValueError("Inconsistent guest CPU slices")
    qualified = 0
    for phase in phases:
        rows = [r for r in records if r["phase"] == phase]
        waits = sorted((int(r["v1"]), int(r["v2"]), int(r["v3"])) for r in rows if r["kind"] == "ready")
        wait_ns = sum(hi - lo for lo, hi, _ in waits)
        if (wait_ns != sum(int(r["v3"]) for r in rows if r["kind"] == "work" and r["label"] == "RenderThread")
                or any(hi <= lo for lo, hi, _ in waits)
                or any(a[1] > b[0] for a, b in zip(waits, waits[1:]))
                or len({tid for _, _, tid in waits}) > 1):
            raise ValueError(f"Trace does not describe one non-overlapping RenderThread wait sequence in {phase}")
        if not waits:
            print(f"STACK_GUEST_WAIT phase={phase} readyMs=0.00 qualified=true")
            qualified += 1
            continue
        if set(by_core) != core_ids:
            print(f"STACK_GUEST_WAIT phase={phase} qualified=false why=missing_core")
            continue
        totals, busy_events = {}, {}
        coverage = []
        for cpu in sorted(core_ids):
            slices = by_core[cpu]
            covered, i, j = 0, 0, 0
            while i < len(waits) and j < len(slices):
                w_start, w_end, waiter = waits[i]
                s_start, s_end, group, running = slices[j]
                lo, hi = max(w_start, s_start), min(w_end, s_end)
                if lo < hi:
                    if waiter == running:
                        raise ValueError(f"RenderThread appears to be running while runnable in {phase}")
                    covered += hi - lo
                    totals[group] = totals.get(group, 0) + hi - lo
                    if group != "idle":
                        busy_events[lo] = busy_events.get(lo, 0) + 1
                        busy_events[hi] = busy_events.get(hi, 0) - 1
                if w_end <= s_end:
                    i += 1
                if s_end <= w_end:
                    j += 1
            coverage.append(covered / wait_ns)
        all_busy, active, last = 0, 0, 0
        for ts, delta in sorted(busy_events.items()):
            if active == len(core_ids):
                all_busy += ts - last
            active += delta
            last = ts
        eligible = min(coverage) >= .95
        qualified += eligible
        available = len(core_ids) * wait_ns
        parts = " ".join(f"{key}Pct={100 * value / available:.2f}" for key, value in sorted(totals.items()))
        print(f"STACK_GUEST_WAIT phase={phase} readyMs={wait_ns / 1e6:.2f} qualified={str(eligible).lower()} "
              f"minCoreCoveragePct={100 * min(coverage):.2f} allBusyPct={100 * all_busy / wait_ns:.2f} {parts}")
    print(f"STACK_GUEST_SCREEN qualifiedPhases={qualified}/{len(phases)} causalClaim=false")


def guest_uptime_bracket(adb):
    bounds = []
    for _ in range(3):
        begin = time.monotonic_ns()
        text = subprocess.check_output(
            [adb, "-s", "emulator-5554", "shell", "-T", "cat", "/proc/uptime"],
            encoding="ascii", timeout=2, stderr=subprocess.DEVNULL,
        )
        end = time.monotonic_ns()
        match = re.match(r"(\d+)\.(\d{2})\s", text)
        if match is None:
            raise ValueError("Unexpected guest uptime format")
        whole, fraction = match.groups()
        uptime_ns = int(whole) * 1_000_000_000 + int(fraction) * 10_000_000
        # /proc/uptime rounds down to centiseconds. Include all of the ADB round trip.
        bounds.append((begin - uptime_ns - 10_000_000, end - uptime_ns))
    return min(bounds, key=lambda span: span[1] - span[0])


def sample_stack_host(destination, launcher, adb):
    if (os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
            or os.environ.get("RUNNER_OS") != "Linux" or not launcher.isdecimal() or int(launcher) <= 1
            or not destination.resolve().is_relative_to(Path(os.environ["RUNNER_TEMP"]).resolve())):
        raise ValueError("Host sampler is limited to this hosted test's emulator and scratch")
    stopped = False

    def stop(_signal, _frame):
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)
    sample = {"why": "counters_unavailable"}
    try:
        proc = Path("/proc") / launcher
        if not (proc / "exe").resolve().name.startswith("qemu-system-x86_64"):
            children = (proc / "task" / launcher / "children").read_text(encoding="ascii").split()
            proc, = [Path("/proc") / child for child in children if child.isdecimal()
                     and (Path("/proc") / child / "exe").resolve().name.startswith("qemu-system-x86_64")]
        cores = {}
        for task in (proc / "task").iterdir():
            name = (task / "comm").read_text(encoding="ascii").strip()
            match = re.fullmatch(r"CPU ([0-2])/KVM", name)
            if match:
                cores[int(match[1])] = task / "schedstat"
        if set(cores) == {0, 1, 2}:
            start_clock = guest_uptime_bracket(adb)
            limit = time.monotonic() + 190
            snapshots = []
            while not stopped and time.monotonic() < limit:
                begin = time.monotonic_ns()
                counters = [list(map(int, cores[i].read_text(encoding="ascii").split())) for i in sorted(cores)]
                snapshots.append((begin, time.monotonic_ns(), counters))
                time.sleep(.25)
            sample = {"clock": [start_clock, guest_uptime_bracket(adb)], "snapshots": snapshots}
    except (OSError, ValueError, subprocess.SubprocessError):
        # Hosted kernels and emulator builds do not all expose these counters.
        pass
    with destination.open("x", encoding="utf-8") as output:
        json.dump(sample, output)


def report_stack_host(sample, records):
    if "clock" not in sample:
        print("STACK_HOST_SCREEN available=false why=counters_unavailable")
        return
    low, high = min(a for a, _ in sample["clock"]), max(b for _, b in sample["clock"])
    if high < low or high - low > 100_000_000:
        print("STACK_HOST_SCREEN available=false why=clock_uncertain")
        return
    qualified = 0
    for row in records:
        if row["kind"] != "window":
            continue
        phase = row["phase"]
        duration, start = int(row["v1"]), int(row["v2"])
        inside = [s for s in sample["snapshots"] if s[0] >= start + high and s[1] <= start + duration + low]
        if len(inside) < 2 or inside[-1][0] - inside[0][1] < .80 * duration:
            print(f"STACK_HOST_PHASE phase={phase} available=false why=insufficient_coverage")
            continue
        first, last = inside[0], inside[-1]
        elapsed = last[0] - first[1]
        deltas = [tuple(b - a for a, b in zip(before, after, strict=True))
                  for before, after in zip(first[2], last[2], strict=True)]
        if len(deltas) != 3 or any(cpu <= 0 or wait < 0 or slices <= 0 for cpu, wait, slices in deltas):
            print(f"STACK_HOST_PHASE phase={phase} available=false why=counters_not_advancing")
            continue
        qualified += 1
        cpu_ns, wait_ns, _ = map(sum, zip(*deltas, strict=True))
        print(f"STACK_HOST_PHASE phase={phase} available=true coveredMs={elapsed / 1e6:.2f} "
              f"vcpuCpuMs={cpu_ns / 1e6:.2f} vcpuRunqueueMs={wait_ns / 1e6:.2f}")
    print(f"STACK_HOST_SCREEN qualifiedPhases={qualified}/3 clockBoundMs={(high - low) / 1e6:.2f} causalClaim=false")


def verify_stack_trace(log, processor, trace, host_stats=None):
    lines = log.read_text(encoding="utf-8").splitlines()
    pid, _, _ = stack_ui_receipts(lines)
    windows, _ = stack_jank_windows(lines, "trace")
    def query(stage, sql):
        begin = time.monotonic()
        try:
            output = subprocess.check_output(
                [str(processor), "query", "--format", "csv", str(trace), sql],
                encoding="utf-8", timeout=60,
            )
        except subprocess.TimeoutExpired:
            raise ValueError(f"Trace query exceeded 60 seconds: {stage}") from None
        rows = list(csv.DictReader(output.splitlines()))
        print(f"STACK_TRACE_DB stage={stage} elapsedMs={(time.monotonic() - begin) * 1000:.1f} rows={len(rows)}")
        return rows

    records = query("frames", stack_trace_query(int(pid)))
    report_stack_trace(records, windows)
    if host_stats is not None:
        if host_stats.is_file():
            report_stack_host(json.loads(host_stats.read_text(encoding="utf-8")), records)
        else:
            print("STACK_HOST_SCREEN available=false why=sample_missing")
    report_stack_guest_waits(records, query("schedule", stack_schedule_query(records)))


def check_stack_steady(log, stage):
    """Fixed-scene playback control first; never select a quieter window after the fact."""
    blocks = log.read_text(encoding="utf-8").split("STACK_STEADY_ARM ")[1:]
    arms = ("play",) if stage == "play" else ("play", "quick")
    if len(blocks) != len(arms):
        raise ValueError("Missing or repeated fixed-scene arm")
    results = {}
    pids = set()
    full_video = full_apply = settled = False
    for arm, block in zip(arms, blocks, strict=True):
        header, *lines = block.splitlines()
        match = re.fullmatch(rf"arm={arm} pid=([1-9][0-9]*)", header)
        if not match or match[1] in pids:
            raise ValueError("Wrong arm or reused process in fixed-scene check")
        pids.add(match[1])
        if arm == "quick":
            pid, full_video, full_apply = stack_ui_receipts(lines)
            _, settled = stack_jank_windows(lines, arm)
            if pid != match[1]:
                raise ValueError("Playback and fixed scene came from different processes")
            if "STACK_STEADY_SHORT arm=quick" in lines:
                quick, = [line for line in lines if line.startswith("STACK_AVC_SCAN ")]
                if int(dict(token.split("=", 1) for token in quick.split()[1:])["scanMs"]) >= 5_000:
                    raise ValueError("The five-second observation is missing from a long Quick scan")
                print("STACK_STEADY_SCREEN result=short-exposure matched=false")
                return
        def records(label):
            return [dict(item.split("=", 1) for item in line.split()[1:])
                    for line in lines if line.startswith(label + " ")]

        scene, = records("STACK_STEADY_SCENE")
        ui_rows = records("STACK_STEADY_UI")
        if (scene["source"] != "1920x1080" or scene["voices"] != "6" or scene["warmMs"] != "30000" or
                tuple(row["phase"] for row in ui_rows) != ("pre", "work") or
                (arm == "play" and (scene["starts"] != "0" or scene["runningEnd"] != "false"))):
            raise ValueError("Wrong scene, active control, missing or unordered UI windows")
        points = [int(scene[k]) for k in ("preAt", "workAt", "endAt")]
        hz = float(scene["hz"])
        if not 30 <= hz <= 240 or points != sorted(points):
            raise ValueError("Invalid measured display or playhead")
        same_scene = max(abs(a - b) for a, b in zip(points, (10_000, 15_000, 20_000))) <= 250
        observed = []
        for i, row in enumerate(ui_rows):
            phase = row["phase"]
            duration, frames, late, median, p95, budget = (int(row[k]) for k in
                ("durationMs", "frames", "late", "overrunP50Ns", "overrunP95Ns", "budgetP50Ns"))
            if (duration <= 0 or frames < 12 or not 0 <= late <= frames or median > p95 or budget <= 0 or
                    int(scene[phase + "Position"]) != points[i + 1] - points[i] or
                    abs(int(scene[phase + "Ms"]) - duration) > 10):
                raise ValueError(f"Inconsistent fixed-scene evidence: {arm}/{phase}")
            video = steady_surface_playback(scene, phase) and scene[phase + "Pause"] == "0"
            covered = frames >= 90 and scene[phase + "Missing"] == "0"
            rate = 100 * late / frames
            quiet = covered and rate <= 10 and median <= 0 and abs(budget - 1e9 / hz) <= 2e6
            same_scene &= abs(duration - 5_000) <= 250
            observed.append(dict(video=video, covered=covered, rate=rate, median=median, budget=budget, quiet=quiet))
            print(f"STACK_STEADY_PHASE arm={arm} phase={phase} video={str(video).lower()} "
                  f"quietUI={str(quiet).lower()} late={late}/{frames} overrunP50Ms={median/1e6:.2f} "
                  f"budgetP50Ms={budget/1e6:.2f} startMs={points[i]} endMs={points[i+1]}")
        pre, work = observed
        complete = arm == "play" or (scene["runningEnd"] == "true" and 1 <= int(scene["starts"]) <= 6)
        results[arm] = points, hz, same_scene and complete, pre, work
        if arm == "play":
            proceed = same_scene and all(window["video"] and window["quiet"] for window in observed)
            if stage == "play":
                print(f"STACK_STEADY_NEXT runQuick={str(proceed).lower()}")
                return
            if not proceed:
                raise ValueError("Quick ran without a qualified play-only control")

    p_points, p_hz, _, p_pre, p_work = results["play"]
    q_points, q_hz, q_scene, q_pre, q_work = results["quick"]
    matched = (q_scene and q_pre["video"] and q_pre["quiet"] and q_work["covered"] and abs(q_hz - p_hz) < 1 and
               max(abs(a - b) for a, b in zip(q_points, p_points)) <= 125 and
               abs(q_pre["rate"] - p_pre["rate"]) <= 10 and abs(q_pre["median"] - p_pre["median"]) <= 4e6 and
               abs(q_pre["budget"] - p_pre["budget"]) <= 2e6)
    print(f"STACK_STEADY_SCREEN matched={str(matched).lower()} "
          f"workDeltaPp={q_work['rate']-p_work['rate']:.2f} workDeltaP50Ms={(q_work['median']-p_work['median'])/1e6:.2f} "
          f"quickWorkQuiet={str(q_work['quiet']).lower()} quickWorkVideo={str(q_work['video']).lower()} "
          f"fullVideo={str(full_video).lower()} fullApply={str(full_apply).lower()} settledVideo={str(settled).lower()}")


def compare_stack_jank(log):
    blocks = log.read_text(encoding="utf-8").split("STACK_JANK_ARM ")
    if len(blocks) != 3:
        raise ValueError("Missing or duplicate fresh-process Stack jank arms")
    stats = {}
    clean_transport = True
    pids = set()
    for action, block in zip(("close", "apply"), blocks[1:], strict=True):
        start, *lines = block.splitlines()
        pid, video_ok, outcome_ok = stack_ui_receipts(lines, action)
        if start != f"arm={action} pid={pid}" or pid in pids:
            raise ValueError("Stack Review comparison mixed arms or reused an app process")
        pids.add(pid)
        windows, steady = stack_jank_windows(lines, action)
        clean_transport &= video_ok and outcome_ok and steady
        stats[action] = {row["phase"]: 100 * int(row["late"]) / int(row["frames"]) for row in windows}
    close, apply = stats["close"], stats["apply"]
    stable = clean_transport and abs(close["idle"] - apply["idle"]) <= 10 and abs(close["scan"] - apply["scan"]) <= 10
    changes = {name: [values[phase] - values["idle"] for phase in ("post", "settled")]
               for name, values in stats.items()}
    if not stable:
        result = "unmatched-load"
    elif all(delta > 10 for phase_deltas in changes.values() for delta in phase_deltas):
        result = "both-arms"
    elif all(c <= 10 and a > 10 and a - c >= 10
             for c, a in zip(changes["close"], changes["apply"], strict=True)):
        result = "apply-linked"
    elif all(delta <= 10 for phase_deltas in changes.values() for delta in phase_deltas):
        result = "not-reproduced"
    else:
        result = "mixed"
    print(f"STACK_JANK_SCREEN result={result} cleanTransport={str(clean_transport).lower()} "
          + " ".join(f"{arm}PostDelta={d[0]:.2f} {arm}SettledDelta={d[1]:.2f}" for arm, d in changes.items()))


def compare_stack_scan(log):
    blocks = log.read_text(encoding="utf-8").split("STACK_SCAN_ARM ")
    if len(blocks) != 3:
        raise ValueError("Missing or duplicate live-decode and paced-replay arms")
    results = {}
    pids = set()
    for arm, block in zip(("decode", "replay"), blocks[1:], strict=True):
        start, *lines = block.splitlines()
        pid, video_ok, outcome_ok = stack_ui_receipts(lines)
        if start != f"arm={arm} pid={pid}" or pid in pids:
            raise ValueError("Frame acquisition comparison must use two fresh processes")
        pids.add(pid)
        source, = [dict(token.split("=", 1) for token in line.split()[1:])
                   for line in lines if line.startswith("STACK_SCAN_SOURCE ")]
        original = tuple(map(int, source["sourceWallNs"].split(",")))
        milestones = tuple(map(int, source["suppliedMs"].split(",")))
        windows, steady = stack_jank_windows(lines, arm)
        idle, scan = windows[:2]
        idle_overrun, scan_overrun = (int(row["overrunP50Ns"]) / 1_000_000 for row in (idle, scan))
        idle_budget, scan_budget = (int(row["budgetP50Ns"]) for row in (idle, scan))
        scan_ms = int(scan["durationMs"])
        if (source["liveReads"] != ("6" if arm == "decode" else "0") or
                len(original) != 6 or min(original) <= 0 or sum(original) > 45_000_000_000 or
                len(milestones) != 6 or not 0 < milestones[0] <= milestones[-1] <= scan_ms or
                any(a >= b for a, b in zip(milestones, milestones[1:])) or
                min(idle_budget, scan_budget) <= 0):
            raise ValueError(f"No qualified acquisition or frame budget evidence for {arm}")
        results[arm] = (original, milestones, scan_ms, idle_overrun, scan_overrun - idle_overrun,
                        idle_budget, scan_budget, video_ok and outcome_ok and steady)
    d, r = results["decode"], results["replay"]
    if d[0] != r[0]:
        raise ValueError("Paced replay was not prepared by the same live decoder trial")
    timeline_delta = max(abs(a - b) for a, b in zip(d[1], r[1], strict=True))
    matched = (d[7] and r[7] and timeline_delta <= 1_000 and
               abs(d[2] - r[2]) <= max(750, d[2] * .15) and abs(d[3] - r[3]) <= 4 and
               max(abs(d[5] - r[5]), abs(d[6] - r[6])) <= 2_000_000)
    if not matched:
        result = "unmatched-load"
    elif d[4] >= 6 and r[4] <= 3 and d[4] - r[4] >= 5:
        result = "live-acquisition-linked"
    elif min(d[4], r[4]) >= 6:
        result = "both-arms"
    elif max(d[4], r[4]) <= 3:
        result = "not-reproduced"
    else:
        result = "mixed"
    print(f"STACK_SCAN_SCREEN result={result} decodeMs={d[2]} replayMs={r[2]} "
          f"maxTimelineDeltaMs={timeline_delta} decodeIdleOverrunMs={d[3]:.2f} "
          f"replayIdleOverrunMs={r[3]:.2f} decodeOverrunRiseMs={d[4]:.2f} "
          f"replayOverrunRiseMs={r[4]:.2f} decodeBudgetNs={d[5]},{d[6]} "
          f"replayBudgetNs={r[5]},{r[6]} steadyDecode={str(d[7]).lower()} steadyReplay={str(r[7]).lower()}")


def verify_stack_controls(log):
    stack_controls_receipts(log.read_text(encoding="utf-8").splitlines())


def stack_controls_receipts(lines, seek_target=33_000):
    def receipt(label):
        record, = [dict(token.split("=", 1) for token in line.split()[1:])
                   for line in lines if line.startswith("STACK_CONTROLS_" + label + " ")]
        return record

    scroll, cancel, seek = (receipt(label) for label in ("SCROLL", "CANCEL", "SEEK"))
    pid, video, applied = stack_ui_receipts(lines)
    if (scroll["active"] != "true" or not 0 <= float(scroll["from"]) < float(scroll["to"]) < 10_000 or
            int(scroll["scrollPosition"]) <= 0 or not 0 < int(scroll["scrollMs"]) < 10_000 or
            int(scroll["generationDelta"]) < 0 or int(scroll["pause"]) < 0):
        raise ValueError("The active Stack list did not scroll or no surface/transport evidence was collected")
    take = int(cancel["take"])
    prior = 0 if take == 1 else 594 + 882 * (take - 2)
    last = 594 if take == 1 else prior + 882
    at_tap, closed = (int(cancel[key]) for key in ("framesAtTap", "framesAtClose"))
    cleanup = int(cancel["cleanupMs"])
    if (cancel["pid"] != pid or not 1 <= take <= 6 or not prior < at_tap < last or
            not at_tap <= closed <= last or not 0 <= cleanup <= 10_000 or
            any(cancel.get(key) != value for key, value in {
                "offsets": "null,null,null,125000,null,null", "activeReads": "0", "nativeProcesses": "0",
                "noProposal": "true", "noApply": "true",
            }.items())):
        raise ValueError("Cancel lacked active decode evidence, leaked work, or changed an existing offset")
    if (any(seek.get(key) != value for key, value in {
        "blockedDuringScan": "true", "targetMs": str(seek_target), "revisionDelta": "1",
        "voices": "6", "source": "1920x1080",
    }.items()) or not seek_target - 500 <= int(seek["positionMs"]) <= seek_target + 2_500 or
            abs(int(seek["fromMs"]) - seek_target) < 5_000 or
            not 0 < int(seek["resumeMs"]) <= 10_000):
        raise ValueError("No measured Stack seek and playback recovery after Cancel")
    if seek_target == 1_000 and (int(seek["fromMs"]) - int(seek["positionMs"]) < 5_000 or
                                 int(seek["remainingMs"]) < 68_000):
        raise ValueError("Stack surface trial lacks a clear backwards seek and playback headroom")
    scroll_steady = (scroll["generationDelta"] == "0" and scroll["pause"] == "0" and
                     steady_surface_playback(scroll, "scroll"))
    cancel_steady = cancel["pause"] == "0" and steady_surface_playback(cancel, "cancelled")
    if not (video and applied):
        raise ValueError("A fresh scan after Cancel did not preserve qualified full playback and Apply")
    print(f"STACK_CONTROLS_SCREEN scroll=true seekBlockedDuringScan=true seekAfterCancel=true "
          f"cancel=true freshScan=true cleanupMs={cleanup} cancelTailFrames={closed - at_tap} "
          f"finishedTakeAfterCancel={str(closed == last).lower()} "
          f"scrollVideoContinuous={str(scroll_steady).lower()} cancelVideoContinuous={str(cancel_steady).lower()}")
    return pid, scroll, scroll_steady, cancel_steady


def compare_stack_scroll(log):
    blocks = log.read_text(encoding="utf-8").split("STACK_SURFACE_ARM ")
    if len(blocks) != 3:
        raise ValueError("Expected exactly one detach/hold surface comparison")

    def records(lines, label):
        return [dict(token.split("=", 1) for token in line.split()[1:])
                for line in lines if line.startswith(label + " ")]

    trials = {}
    pids = set()
    for arm, block in zip(("detach", "hold"), blocks[1:], strict=True):
        marker, *lines = block.splitlines()
        pid, scroll, steady, cancel_steady = stack_controls_receipts(lines, seek_target=1_000)
        if marker != f"arm={arm} pid={pid}" or pid in pids:
            raise ValueError("Both surface cases must run in distinct app processes")
        pids.add(pid)
        load, = records(lines, "STACK_SCROLL_LOAD")
        idle, = records(lines, "STACK_SCROLL_IDLE")
        headroom, = records(lines, "STACK_SCROLL_HEADROOM")
        if (load["holding"] != ("true" if arm == "hold" else "false") or load["scrollBudget"] != "true" or
                load["swipeMs"] != "350" or load["decodedAtSwipe"] != "594" or
                not 0 < int(load["nativeWhileScrolling"]) <= 4_410 or
                not 594 < int(load["firstNativeWhileScrolling"]) <= 5_004 or
                int(load["viewportHeight"]) <= 0):
            raise ValueError("Swipe did not start at the same decoder boundary with proved live analysis")
        if headroom["windowMs"] != "2000" or int(headroom["remainingMs"]) < 3_000:
            raise ValueError("Post-Apply playback window not qualified before loop point")
        measurements = records(lines, "STACK_JANK_WINDOW")
        windows = {row["phase"]: row for row in measurements}
        if len(windows) != len(measurements) or not windows.keys() <= {"beforeScroll", "swipeSettle"}:
            raise ValueError("Unexpected UI frame timing windows for the surface comparison")
        for row in windows.values():
            if (not 12 <= int(row["frames"]) or not 0 <= int(row["late"]) <= int(row["frames"]) or
                    not 0 < int(row["durationMs"]) < 10_000 or
                    not 0 < int(row["budgetP50Ns"]) <= int(row["budgetP95Ns"]) or
                    int(row["overrunP50Ns"]) > int(row["overrunP95Ns"])):
                raise ValueError("Invalid intended-vsync UI frame timing")
        idle_ok = idle["pause"] == "0" and steady_surface_playback(idle, "beforeScroll")
        trials[arm] = (scroll, steady, cancel_steady and idle_ok, load, windows)
        ms = int(scroll["scrollMs"])
        print(f"STACK_SCROLL_TRIAL arm={arm} surfaceChanges={scroll['generationDelta']} "
              f"videoFps={1000 * int(scroll['scrollRendered']) / ms:.2f} dropped={scroll['scrollDropped']} "
              f"gaps={scroll['scrollGaps']} scrollMs={ms} idleVideo={str(idle_ok).lower()}")

    ds, dv, di, dl, dw = trials["detach"]
    hs, hv, hi, hl, hw = trials["hold"]
    def travel(row):
        return float(row["to"]) - float(row["from"])
    same_work = (
        di and hi and dl["viewportHeight"] == hl["viewportHeight"] and
        abs(float(ds["from"]) - float(hs["from"])) <= 1 and
        abs(travel(ds) - travel(hs)) <= max(24, travel(ds) * .15) and
        abs(int(dl["firstNativeWhileScrolling"]) - int(hl["firstNativeWhileScrolling"])) <= 882
    )
    if not same_work:
        video = "unmatched"
    elif int(ds["generationDelta"]) == 0 or dv:
        video = "detach-not-reproduced"
    else:
        video = "preserved" if hv else "not-preserved"

    def late_rate(window):
        return 100 * int(window["late"]) / int(window["frames"])
    def overrun(window):
        return int(window["overrunP50Ns"]) / 1_000_000

    ui, delta_late, delta_overrun = "unmatched", "-", "-"
    if same_work and len(dw) == len(hw) == 2:
        d0, d1 = dw["beforeScroll"], dw["swipeSettle"]
        h0, h1 = hw["beforeScroll"], hw["swipeSettle"]
        time_ok = (all(1_900 <= int(row["durationMs"]) <= 2_800 for row in (d0, h0)) and
                   abs(int(d1["durationMs"]) - int(h1["durationMs"])) <= max(750, int(d1["durationMs"]) * .25))
        budgets_ok = all(abs(int(a["budgetP50Ns"]) - int(b["budgetP50Ns"])) <= 2_000_000
                         for a, b in ((d0, h0), (d1, h1)))
        if time_ok and budgets_ok and abs(late_rate(d0) - late_rate(h0)) <= 10 and abs(overrun(d0) - overrun(h0)) <= 4:
            late_change = (late_rate(h1) - late_rate(h0)) - (late_rate(d1) - late_rate(d0))
            overrun_change = (overrun(h1) - overrun(h0)) - (overrun(d1) - overrun(d0))
            ui = "regressed" if late_change > 10 or overrun_change > 3 else "no-regression-in-window"
            delta_late, delta_overrun = f"{late_change:.2f}", f"{overrun_change:.2f}"
    print(f"STACK_SCROLL_SURFACE_SCREEN video={video} ui={ui} "
          f"sameWork={str(same_work).lower()} lateChangePp={delta_late} medianOverrunChangeMs={delta_overrun}")


def verify_review_receipt(path, phase):
    suite = ET.parse(path).getroot()
    if any(suite.attrib.get(key) != value for key, value in
           {"tests": "1", "skipped": "0", "errors": "0", "failures": "1" if phase == "baseline" else "0"}.items()):
        raise ValueError("Unit test receipt cannot establish the intended result")
    cases = suite.findall("testcase")
    if len(cases) != 1 or cases[0].attrib.get("name") != "rejectsStalePictureApply":
        raise ValueError("The receipt is not for the exact review command test")
    stdout = suite.findtext("system-out", default="")
    if "CONTROL existing-sound-guard expected=true actual=true" not in stdout:
        raise ValueError("The compatibility controls did not run")
    if phase == "baseline":
        failures = cases[0].findall("failure")
        if (len(failures) != 1 or failures[0].attrib.get("type") != "java.lang.AssertionError"
                or "A stale picture proposal reached the playback command" not in failures[0].attrib.get("message", "")
                or "STALE_PICTURE_COMMANDS=5/5" not in stdout):
            raise ValueError("Baseline did not fail on stale Apply")
    elif "STALE_PICTURE_COMMANDS=0/5" not in stdout or "PICTURE_REVIEW_COMMAND_ORACLE=PASS" not in stdout:
        raise ValueError("Candidate did not block stale Apply")
    for line in stdout.splitlines():
        if line.startswith(("CONTROL ", "STALE ", "STALE_PICTURE_COMMANDS=")):
            print(f"phase={phase} {line}")
    print(f"REVIEW_FRESHNESS_{phase.upper()}=QUALIFIED")


def stage_optimized_source(module, payload):
    root = module / "src/main/java/com/local/listentomusic"
    observer = "com.local.listentomusic.playback.CloudOptimizedPlay"
    def once(rel, old, new):
        file = root / rel
        data = file.read_text(encoding="utf-8")
        if data.count(old) != 1:
            raise ValueError(f"Observer anchor changed: {rel}")
        file.write_text(data.replace(old, new), encoding="utf-8")
    anchor = "        val root = findViewById<View>(android.R.id.content)"
    once("MainActivity.kt", anchor, f"        {observer}.start(this, viewModel)\n" + anchor)
    anchor = "    val stackPage = screen == Screen.LIBRARY && libraryPager.currentPage == 0"
    once("ui/GreaterArtApp.kt", anchor, anchor + f"\n    LaunchedEffect(stackPage) {{ {observer}.stackVisible = stackPage }}")
    anchor = "        player.setVideoFrameMetadataListener(com.local.listentomusic.ambient.FrameAmbientPlayback)"
    once("playback/PlaybackService.kt", anchor, """        CloudOptimizedPlay.primary = player
        player.setVideoFrameMetadataListener { pts, release, format, media ->
            com.local.listentomusic.ambient.FrameAmbientPlayback.onVideoFrameAboutToBeRendered(pts, release, format, media)
            CloudOptimizedPlay.rendered()
        }""")
    anchor = "): Result = withContext(Dispatchers.Default) {"
    once("playback/StackPictureAlign.kt", anchor, anchor + "\n        CloudOptimizedPlay.scans.incrementAndGet()")
    with (root / "playback/CloudOptimizedPlay.kt").open("x", encoding="utf-8") as output:
        output.write(payload)


def prepare_optimized_play(scratch):
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise ValueError("Synthetic optimized build requires the disposable standard hosted runner")
    root = Path(os.environ["GITHUB_WORKSPACE"]).resolve() / "greater-art-source"
    module = root / "greater-art/app"
    kit = Path(__file__).with_name("CloudPictureProbeTest.kt").read_text(encoding="utf-8")
    begin, end = "/* GA_OPTIMIZED_PLAY_BEGIN\n", "\nGA_OPTIMIZED_PLAY_END */"
    if kit.count(begin) != 1 or kit.count(end) != 1:
        raise ValueError("Missing unique optimized observer")
    stage_optimized_source(module, kit.split(begin)[1].split(end)[0] + "\n")
    stage = scratch / "opt-holdout"
    stage.mkdir()
    assets = module / "src/main/assets/ga-opt-play"
    assets.mkdir(parents=True, exist_ok=False)
    generate_edit_mix(stage, holdout=True)
    for i in range(6):
        name, fps = f"editmix-3-{i}.mp4", 30 if i == 0 else 24
        verified_stack_remux(stage / name, assets / name, 72 * fps, fps)
    prefix = "greater-art/app/src/main/"
    kotlin = prefix + "java/com/local/listentomusic/"
    allowed = {kotlin + f for f in ("MainActivity.kt", "ui/GreaterArtApp.kt", "playback/PlaybackService.kt",
              "playback/StackPictureAlign.kt", "playback/CloudOptimizedPlay.kt")}
    allowed.update(prefix + f"assets/ga-opt-play/editmix-3-{i}.mp4" for i in range(6))
    changed = subprocess.check_output(["git", "-C", root, "status", "--porcelain", "--untracked-files=all"], text=True)
    if {row[3:] for row in changed.splitlines()} != allowed:
        raise ValueError("The disposable source differs outside the observation hooks and generated fixtures")


    if os.environ.get("GA_STACK_REDRAW") == "1":
        code = module / "src/main/java/com/local/listentomusic"
        changed = stack_redraw_sources({key: (code / key).read_text(encoding="utf-8") for key in REDRAW_PATHS})
        for key, source in changed.items():
            (code / key).write_text(source, encoding="utf-8")
        added = {kotlin + key for key in REDRAW_PATHS}
        status = subprocess.check_output(["git", "-C", root, "status", "--porcelain", "--untracked-files=all"], text=True)
        if {line[3:] for line in status.splitlines()} != allowed | added:
            raise ValueError("Changed files outside the hosted redraw measurement")


REDRAW_PATHS = ("ui/GreaterArtApp.kt", "ui/StackScreen.kt", "ui/components/AppBackground.kt", "playback/CloudOptimizedPlay.kt")


def stack_redraw_sources(inputs):
    """Only for an ephemeral R8 build. Both arms use the same immutable observer modifiers."""
    files = dict(inputs)
    shell, stack, bg, driver = REDRAW_PATHS
    node = "com.local.listentomusic.playback.CloudOptimizedPlay"
    def edit(key, old, new):
        if files[key].count(old) != 1:
            raise ValueError(f"Stack redraw source anchor changed: {key} {old[:48]}")
        files[key] = files[key].replace(old, new)
    def side(key, anchor, index):
        edit(key, anchor, f"    androidx.compose.runtime.SideEffect {{ {node}.hit({index}) }}\n" + anchor)
    side(shell, "    val library by viewModel.library.collectAsStateWithLifecycle()", 0)
    edit(stack, "    val session by StackPlayback.state.collectAsStateWithLifecycle()", f"""    val separated = {node}.isolate.value
    androidx.compose.runtime.SideEffect {{ {node}.hit(1); {node}.layerApplied = separated }}
    val session by StackPlayback.state.collectAsStateWithLifecycle()""")
    edit(stack, 'Modifier.fillMaxSize().inspectElement("STACK_SCREEN",',
         f'Modifier.fillMaxSize().then(if (separated) {node}.separatePanel else {node}.panel).inspectElement("STACK_SCREEN",')
    side(stack, "    val path = slot.file.path\n    val rowColor", 2)
    edit(stack, '.inspectElement("STACK_TRACK_ROW", slot.file.name)', f'.then({node}.row).inspectElement("STACK_TRACK_ROW", slot.file.name)')
    side(bg, "    val scrolling = listScrolling?.value ?: false", 3)
    edit(bg, "Box(modifier.fillMaxSize().graphicsLayer())", f"Box(modifier.fillMaxSize().graphicsLayer().then({node}.backdrop))")
    anchor = "        update = { view ->\n            view.resizeMode = when (scaleMode)"
    # The file has two AndroidViews; instrument the primary lease only.
    first, sep, tail = files[bg].partition("internal fun PrimaryVideoBackground(")
    primary, end, rest = tail.partition("private fun BackgroundVideo(")
    if not sep or not end or primary.count(anchor) != 1:
        raise ValueError("Native primary background anchor changed")
    files[bg] = first + sep + primary.replace(anchor, anchor.replace("            view.resizeMode", f"            {node}.hit(4)\n            view.resizeMode")) + end + rest
    edit(driver, "import android.content.ContentValues", """import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.drawWithContent
import androidx.compose.ui.graphics.graphicsLayer
import java.util.concurrent.atomic.AtomicLongArray
import android.content.ContentValues""")
    edit(driver, "    var stackVisible = false", """    val isolate = androidx.compose.runtime.mutableStateOf(false)
    var layerApplied = false
    private val hits = AtomicLongArray(8)
    fun hit(id: Int) { hits.incrementAndGet(id) }
    // Count actual CPU-side display-list recording, not GPU composition or physical presentation.
    val panel = Modifier.drawWithContent { hit(5); drawContent() }
    val separatePanel = Modifier.graphicsLayer().then(panel)
    val row = Modifier.drawWithContent { hit(6); drawContent() }
    val backdrop = Modifier.drawWithContent { hit(7); drawContent() }
    private fun counts() = LongArray(hits.length()) { hits.get(it) }
    var stackVisible = false""")
    edit(driver, "                    val start = at(10_000)\n                    val middle = at(15_000)\n                    val end = at(20_000)", """                    val calibrated = counts()
                    Log.i(TAG, "OPT_PROBES initial=" + calibrated.joinToString(","))
                    check(calibrated.all { it > 0 }) { "unobserved initial composition, AndroidView update or first draw" }
                    for ((i, separate) in listOf(false, true, true, false).withIndex()) {
                    isolate.value = separate
                    if (i > 0) {
                        val seek = SystemClock.elapsedRealtime()
                        StackPlayback.seek(1_000)
                        withTimeout(15_000) { while (!ready() || player.currentPosition !in 900L..4_000L || previousFrame.get() <= seek) delay(50) }
                    }
                    val start = at(10_000)
                    check(layerApplied == separate)
                    val ca = counts()
                    val end = at(15_000)
                    val cb = counts()
                    check(layerApplied == separate)
                    val delta = cb.indices.joinToString(",") { (cb[it] - ca[it]).toString() }
                    Log.i(TAG, "OPT_DRAW i=$i separate=$separate lease=$lease counts=$delta")""")
    edit(driver, "listOf(start to middle, middle to end).forEachIndexed { i, (a, b) ->", "run { val a = start; val b = end")
    edit(driver, "synchronized(metrics) { metrics.toList() }", "synchronized(metrics) { metrics.toList().also { metrics.clear() } }")
    edit(driver, '                    Log.i(TAG, "OPT_DONE voices=6', '                    }\n                    Log.i(TAG, "OPT_DONE voices=6')
    return files


def check_redraw_play(lines):
    def records(tag):
        return [dict(t.split("=", 1) for t in row.split()[1:]) for row in lines if row.startswith(tag + " ")]
    ready, = records("OPT_READY")
    start, = records("OPT_PLAY")
    done, = records("OPT_DONE")
    probe, = records("OPT_PROBES")
    if (ready != dict(sources="6", width="1920", height="1080", rates="30,24,24,24,24,24") or
            start != dict(voices="6", playing="true", offsetsSeeded="true", warmMs="30000") or
            done != dict(voices="6", scans="0", geometry="1920x1080", nativeFps="30", speed="1", focus="stack")):
        raise ValueError("Wrong optimized scene, voices, or quality")
    counts = lambda v: [int(x) for x in v.split(",")]
    initial = counts(probe["initial"])
    windows, draws = records("OPT_WINDOW"), records("OPT_DRAW")
    if len(initial) != 8 or min(initial) <= 0 or len(windows) != 4 or len(draws) != 4:
        raise ValueError("Incomplete redraw calibration or comparison")
    phases = [r.split(" ", 1)[0] for r in lines if r.startswith(("OPT_DRAW ", "OPT_WINDOW "))]
    if phases != ["OPT_DRAW","OPT_WINDOW"] * 4:
        raise ValueError("Out-of-order windows")
    if len({w["hz"] for w in windows}) != 1 or len({d["lease"] for d in draws}) != 1 or int(draws[0]["lease"]) < 0:
        raise ValueError("Changed surface or display")
    layer, stats = (False, True, True, False), []
    for i, (draw, window) in enumerate(zip(draws, windows)):
        c = counts(draw["counts"])
        w = {key:int(v) for key,v in window.items() if key != "hz"}
        hz = float(window["hz"])
        if (w["i"] != i or draw["i"] != str(i) or draw["separate"] != str(layer[i]).lower() or
            len(c) != 8 or min(c) < 0 or not 30 <= hz <= 240 or abs(w["from"]-10_000)>250 or
            abs(w["to"]-15_000)>250 or abs(w["ms"]-5000)>250 or min(w["pause"],w["buffer"],w["gaps"],w["drops"],w["render"])<0 or
            w["frames"]<12 or w["missing"]!=0 or not 0<=w["late"]<=w["frames"] or w["p50"]>w["p95"] or w["budget"]<=0):
            raise ValueError("Invalid fixed-scene frame or foreground counters")
        native = (9*w["ms"] <= 10*(w["to"]-w["from"]) <= 11*w["ms"] and w["render"]*1000>=28*w["ms"] and
                  w["drops"]*20<=w["render"]+w["drops"] and w["gaps"]==w["pause"]==w["buffer"]==0)
        quiet = (w["frames"]>=90 and w["late"]*10<=w["frames"] and w["p50"]<=0 and abs(w["budget"]-1e9/hz)<=2e6)
        stats.append((w, c, native, quiet))
        print(f"REDRAW_RESULT arm={i} layer={layer[i]} frames={w['frames']} late={w['late']} native={native} quiet={quiet} "
              f"shellCommits={c[0]} stackCommits={c[1]} rowCommits={c[2]} backgroundCommits={c[3]} "
              f"nativeViewUpdates={c[4]} stackDraw={c[5]} rowDraw={c[6]} backgroundDraw={c[7]}", flush=True)
    candidates = []
    for aa, bb in ((0,1),(3,2)):
        a, ca, na, _ = stats[aa]; b, cb, nb, _ = stats[bb]
        matched = (na and nb and abs(a["budget"]-b["budget"])<=2_000_000 and abs(a["ms"]-b["ms"])<=250)
        gain = a["late"]/a["frames"]-b["late"]/b["frames"]
        halved = ca[5]>=10 and cb[5]*2<=ca[5]
        supports = matched and halved and gain>=.10 and a["p50"]-b["p50"]>=3_000_000
        candidates.append(supports)
        print(f"REDRAW_PAIR order={aa},{bb} comparable={matched} lateDifferencePoints={gain*100:.2f} "
              f"medianOverrunImprovementMs={(a['p50']-b['p50'])/1e6:.2f} panelDrawHalved={halved} supports={supports}", flush=True)
    print(f"REDRAW_CONCLUSION twoPairsSupportLayer={all(candidates)} "
          f"absoluteQuietAll={all(x[3] for x in stats)} fullRateAll={all(x[2] for x in stats)}", flush=True)
    if not all(x[2] and x[3] for x in stats):
        raise ValueError("Redraw observation complete; unchanged full-rate and absolute quiet UI gates did not all pass")


def check_optimized_play(lines):
    def records(tag):
        return [dict(token.split("=", 1) for token in row.split()[1:]) for row in lines if row.startswith(tag + " ")]
    ready, = records("OPT_READY")
    play, = records("OPT_PLAY")
    done, = records("OPT_DONE")
    if (ready != dict(sources="6", width="1920", height="1080", rates="30,24,24,24,24,24") or
            play != dict(voices="6", playing="true", offsetsSeeded="true", warmMs="30000") or
            done != dict(voices="6", scans="0", geometry="1920x1080", nativeFps="30", speed="1", focus="stack")):
        raise ValueError("Missing optimized native Stack control evidence")
    windows = records("OPT_WINDOW")
    if len(windows) != 2 or windows[0]["to"] != windows[1]["from"] or windows[0]["hz"] != windows[1]["hz"]:
        raise ValueError("The two fixed windows must be adjacent on the same display")
    passed = True
    for i, w in enumerate(windows):
        start, end, ms, frames, late, render, drops, p50, p95, budget = (
            int(w[key]) for key in ("from", "to", "ms", "frames", "late", "render", "drops", "p50", "p95", "budget"))
        hz = float(w["hz"])
        if (int(w["i"]) != i or abs(start - (10000 + 5000*i)) > 250 or abs(end - (15000 + 5000*i)) > 250 or
                abs(ms - 5000) > 250 or frames < 12 or not 0 <= late <= frames or not 30 <= hz <= 240 or
                min(render, drops, int(w["missing"]), int(w["pause"]), int(w["buffer"]), int(w["gaps"])) < 0 or
                p50 > p95 or budget <= 0):
            raise ValueError("Invalid optimized fixed-scene receipt")
        video = (ms*9 <= (end-start)*10 <= ms*11 and render*1000 >= 28*ms and drops*20 <= render+drops and
                 all(int(w[k]) == 0 for k in ("gaps", "pause", "buffer")))
        quiet = (frames >= 90 and int(w["missing"]) == 0 and late*10 <= frames and p50 <= 0 and abs(budget-1e9/hz) <= 2e6)
        print(f"OPT_RESULT window={i+1} nativeVideo={video} quietUI={quiet} rendered={render} dropped={drops} "
              f"late={late}/{frames} p50Ms={p50/1e6:.2f} p95Ms={p95/1e6:.2f}", flush=True)
        passed &= video and quiet
    if not passed:
        raise ValueError("No quiet optimized playback baseline. Do not attribute this result to the picture scan.")


def run_optimized_play(adb_and_serial):
    import queue
    import threading
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or adb_and_serial[1] != "emulator-5554":
        raise ValueError("Only the hosted synthetic guest is in scope")
    adb = [adb_and_serial[0], "-s", adb_and_serial[1]]
    pkg = "com.local.listentomusic"
    def call(*args):
        result = subprocess.run([*adb, *args], timeout=18, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if result.returncode:
            # With am start -W, Android can put the rejection on stdout. A plain
            # CalledProcessError hides it and makes a refused launch look like a crash.
            reason = " | ".join(s.strip() for s in result.stdout.splitlines() if s.strip())[:800]
            raise RuntimeError(f"ADB {args[:3]} exit={result.returncode}: {reason or 'no device message'}")
        return result.stdout
    call("logcat", "-c")
    stream = subprocess.Popen([*adb, "logcat", "-v", "raw", "-s", "GA-OptStack:I"], stdout=subprocess.PIPE, text=True)
    inbox = queue.Queue()
    def drain():
        for row in stream.stdout:
            inbox.put(row.strip())
        inbox.put(None)
    threading.Thread(target=drain, daemon=True).start()
    try:
        intent = ("-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER")
        resolved = call("shell", "cmd", "package", "resolve-activity", "--brief", *intent, "-p", pkg).splitlines()
        expected = {pkg + "/.LauncherActivity", pkg + "/" + pkg + ".LauncherActivity"}
        if not resolved or resolved[-1].strip() not in expected:
            raise ValueError("The installed package has no matching public launcher")
        try:
            status = call("shell", "am", "start", "-W", *intent, "-n", resolved[-1].strip(), "-f", "0x10200000")
            if "Status: ok" not in status.splitlines():
                raise ValueError(f"Missing launch confirmation: {status.strip()[:600]}")
        except (RuntimeError, subprocess.TimeoutExpired, ValueError):
            # Observe only; do not start the activity again or count a failed launch as a pass.
            for name, command in (("focus", ("shell", "dumpsys", "window", "windows")),
                                  ("process", ("shell", "pidof", pkg)),
                                  ("observer", ("logcat", "-d", "-v", "raw", "-s", "GA-OptStack:I"))):
                try:
                    reply = subprocess.run([*adb, *command], capture_output=True, text=True, timeout=6)
                    if name == "focus":
                        focus = [line for line in reply.stdout.splitlines() if "mCurrentFocus=" in line or "mFocusedApp=" in line]
                        evidence = (f"known={bool(focus)} targetFocused={any(pkg in q for q in focus)}")
                    elif name == "process":
                        evidence = f"targetPresent={reply.returncode == 0 and bool(reply.stdout.strip())}"
                    else:
                        evidence = f"ready={'OPT_READY ' in reply.stdout} error={'OPT_ERROR ' in reply.stdout}"
                    print(f"OPT_LAUNCH_DIAG {name} {evidence}", flush=True)
                except (OSError, subprocess.TimeoutExpired):
                    print(f"OPT_LAUNCH_DIAG {name} unavailable", flush=True)
            raise
        print("OPT_LAUNCH entry=MAIN/LAUNCHER verified=true", flush=True)
        lines = []
        deadline = time.monotonic() + 150
        tapped = False
        while True:
            try:
                row = inbox.get(timeout=max(.1, deadline-time.monotonic()))
            except queue.Empty:
                raise ValueError("No complete observation from the hosted guest") from None
            if row is None or time.monotonic() > deadline:
                raise ValueError("Hosted Android observation ended before its receipt")
            if not row.startswith("OPT_"):
                continue
            print(row, flush=True)
            lines.append(row)
            if row.startswith("OPT_ERROR"):
                raise ValueError("Android observer did not finish")
            if row.startswith("OPT_READY"):
                if tapped:
                    raise ValueError("Activity restarted during the experiment")
                route = "/data/local/tmp/ga-opt-stack-ui.xml"
                for _ in range(3):
                    call("shell", "uiautomator", "dump", "--compressed", route)
                    document = ET.fromstring(call("exec-out", "cat", route))
                    nodes = [n for n in document.iter("node") if n.get("package") == pkg and n.get("content-desc") == "Stack"]
                    if len(nodes) == 1:
                        break
                    time.sleep(.5)
                else:
                    raise ValueError("The actual Stack tab was not exposed")
                bounds = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", nodes[0].get("bounds", ""))
                if not bounds:
                    raise ValueError("Stack tab had no touch bounds")
                x,y,r,b = map(int, bounds.groups())
                if r <= x or b <= y:
                    raise ValueError("Stack tab has an empty touch target")
                call("shell", "input", "tap", str((x+r)//2), str((y+b)//2))
                tapped = True
                print("OPT_EXTERNAL_TAP target=Stack count=1 subsequentInput=none", flush=True)
            if row.startswith("OPT_DONE"):
                if not tapped:
                    raise ValueError("Stack did not open through its normal tab")
                if os.environ.get("GA_STACK_REDRAW") == "1":
                    check_redraw_play(lines)
                else:
                    check_optimized_play(lines)
                return
    finally:
        stream.terminate()
        stream.wait(timeout=5)


def launcher_only(adb_and_serial):
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or adb_and_serial[1] != "emulator-5554":
        raise ValueError("Launcher diagnosis is limited to the disposable GitHub guest")
    adb = [adb_and_serial[0], "-s", adb_and_serial[1]]
    pkg = "com.local.listentomusic"
    def cmd(*args):
        return subprocess.run([*adb, "shell", *args], timeout=22, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    def focus():
        result = cmd("dumpsys", "window")
        current = [t for t in result.stdout.splitlines() if "mCurrentFocus=" in t]
        main = any(pkg + "/.MainActivity" in t or pkg + "/" + pkg + ".MainActivity" in t for t in current)
        return result.returncode == 0 and bool(current), main
    intent = ("-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER")
    resolved = cmd("cmd", "package", "resolve-activity", "--brief", *intent, "-p", pkg)
    found = [s.strip() for s in resolved.stdout.splitlines() if s.strip()]
    if resolved.returncode or not found or found[-1] not in {pkg + "/.LauncherActivity", pkg + "/" + pkg + ".LauncherActivity"}:
        raise ValueError("Archived APK does not have the same public launcher contract")
    print("LAUNCH_ENV boot=" + cmd("getprop", "sys.boot_completed").stdout.strip() +
          " provisioned=" + cmd("settings", "get", "global", "device_provisioned").stdout.strip() +
          " setupComplete=" + cmd("settings", "get", "secure", "user_setup_complete").stdout.strip() +
          " component=" + found[-1], flush=True)
    results = []
    for arm, tail in (("package", ("-p", pkg)), ("icon", ("-n", found[-1], "-f", "0x10200000"))):
        # Package arm starts from untouched fresh installation, just like P58C.
        # Do not retry it. Reset only this owned guest app for the icon arm.
        if arm == "icon":
            cmd("am", "force-stop", pkg).check_returncode()
        user = next((q for q in cmd("dumpsys", "package", pkg).stdout.splitlines()
                     if re.search(r"User 0:.*\bstopped=(true|false)", q)), "")
        stopped = re.search(r"\bstopped=(true|false)", user)
        start = cmd("am", "start", "-W", *intent, *tail)
        log = " | ".join(t.strip() for t in start.stdout.splitlines() if t.strip())[:1200]
        print(f"LAUNCH_COMMAND arm={arm} stopped={stopped[1] if stopped else 'unknown'} exit={start.returncode} output={log}", flush=True)
        until = time.monotonic() + 7
        known, main = focus()
        while not main and time.monotonic() < until:
            time.sleep(.45)
            known, main = focus()
        pid = cmd("pidof", pkg)
        ok = start.returncode == 0 and "Status: ok" in start.stdout.splitlines() and main and pid.returncode == 0
        print(f"LAUNCH_FOCUS arm={arm} focusKnown={known} targetMain={main} targetProcess={pid.returncode == 0} qualified={ok}", flush=True)
        results.append(ok)
    print(f"LAUNCH_RESULT package={results[0]} icon={results[1]} scope=archived-launch-only", flush=True)
    if not results[1]:
        raise ValueError("No verified icon-to-MainActivity launch; do not run a timing benchmark")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New fixture directory or existing benchmark log")
    parser.add_argument("--workers", action="store_true", help="Generate three extra related videos for worker testing")
    parser.add_argument("--compare-workers", action="store_true", help="Compare the ten records in a benchmark log")
    parser.add_argument("--compare-routes", type=int, choices=[1, 5], help="Qualify one decoder pair or compare five")
    parser.add_argument("--compare-wider-playback", type=int, choices=[1, 3], help="Qualify Wider evidence with video playing")
    parser.add_argument("--route-case", choices=["reference", "matched", "conflicting"], default="reference")
    parser.add_argument("--hd", action="store_true", help="Use the 1080p active-playback profile")
    parser.add_argument("--reference-only", action="store_true", help="Only generate the 1080p reference and motion video")
    parser.add_argument("--companion-probe", action="store_true", help="Generate the +500 ms and conflicting-cut companions")
    parser.add_argument("--extend-wider-playback", action="store_true", help="Keep the native player fed throughout the interrupted-Wider test")
    parser.add_argument("--wider-fixtures", action="store_true", help="Generate the 60 fps off-phase Wider control")
    parser.add_argument("--overlay-wider", action="store_true", help="Instrument the disposable decoder for raw frame parity")
    parser.add_argument("--prepare-review", action="store_true", help="Stage the pinned synthetic Apply test and patch")
    parser.add_argument("--verify-review-receipt", choices=["baseline", "candidate"], help="Require the intended red or green Apply test")
    parser.add_argument("--prepare-stack-flow", action="store_true", help="Stage the real Stack flow and generated fixtures")
    parser.add_argument("--prepare-optimized-play", action="store_true", help="Stage the isolated R8 no-driver Stack control")
    parser.add_argument("--run-optimized-play", nargs=2, metavar=("ADB", "SERIAL"), help="Measure two untouched live Stack windows")
    parser.add_argument("--launcher-only", nargs=2, metavar=("ADB", "SERIAL"), help="Diagnose two normal launcher intents without a build or scan")
    parser.add_argument("--verify-stack-flow", choices=["baseline", "candidate"], help="Require actual native Stack receipt")
    parser.add_argument("--prepare-wider-flow", action="store_true", help="Stage a real Quick deadline and user Wider retry")
    parser.add_argument("--verify-wider-flow", action="store_true", help="Compare real Stack UI receipts with and without reuse")
    parser.add_argument("--verify-wider-partial", action="store_true", help="Check native receipts after an interrupted Quick window")
    parser.add_argument("--prepare-complete-quick", action="store_true", help="Add observation hooks in disposable Quick decoder")
    parser.add_argument("--compare-complete-quick", type=int, choices=[1, 5], help="Qualify whole-scan evidence")
    parser.add_argument("--prepare-quick-profile", action="store_true", help="Observe unchanged Quick on the hosted emulator")
    parser.add_argument("--verify-quick-profile", action="store_true", help="Validate stage and partial-window receipts")
    parser.add_argument("--prepare-quick-callbacks", action="store_true", help="Stage exact-reference buffer delivery test")
    parser.add_argument("--compare-quick-callbacks", type=int, choices=[1, 2], help="Compare same-frame callback delivery")
    parser.add_argument("--callback-codec", choices=["local", "platform"], default="local", help="Require the selected Android decoder route")
    parser.add_argument("--prepare-direct-avc", action="store_true", help="Stage the isolated direct AVC and unchanged-matcher probe")
    parser.add_argument("--cadence-fixtures", action="store_true", help="Qualify independent 24/30 fps 1080p scene clocks")
    parser.add_argument("--cut-holdout", action="store_true", help="Qualify independent 30/24 fps reversed-cadence source clips")
    parser.add_argument("--edit-mix", action="store_true", help="Qualify independent edits, a real repeated motif, and dissolve timing")
    parser.add_argument("--edit-holdout", action="store_true", help="Qualify unseen eased transitions and same-midpoint mismatches")
    parser.add_argument("--verify-direct-avc", action="store_true", help="Verify the hosted native decode and matcher receipts")
    parser.add_argument("--prepare-direct-avc-android", action="store_true", help="Stage the synthetic hosted Android decoder probe")
    parser.add_argument("--verify-direct-avc-android", choices=["candidate", "pair"], help="Check Android Quick and native playback receipts")
    parser.add_argument("--prepare-direct-avc-stack", action="store_true", help="Stage the P38 reader for the actual hosted Stack screen")
    parser.add_argument("--verify-direct-avc-stack", action="store_true", help="Require exact Quick, Review, Apply and production playback evidence")
    parser.add_argument("--verify-edge-apk", action="store_true", help="Check all six P64 fixture hashes inside the built test APK before boot")
    parser.add_argument("--luma-screen", choices=("first","remaining"), help="Compare native picture evidence and acquisition under a fixed hosted decode load")
    parser.add_argument("--cold-cost-stage", action="store_true", help="Observe the original reader on its own Android thread")
    parser.add_argument("--frame-events-stage", action="store_true", help="Observe drawing, frame release and window times on the hosted runner only")
    parser.add_argument("--clue-benchmark", action="store_true", help="Compare a distinctive reference clip against full-window Quick on generated media")
    parser.add_argument("--frame-events-report", action="store_true", help="Report clock-matched frame events without claiming physical presentation")
    parser.add_argument("--cold-cost-report", action="store_true", help="Validate the six timing records before interpreting the UI verdict")
    parser.add_argument("--compare-stack-jank", action="store_true", help="Compare Close versus Apply under the same real Stack workload")
    parser.add_argument("--compare-stack-scan", action="store_true", help="Compare live picture acquisition with paced exact-frame replay")
    parser.add_argument("--verify-stack-controls", action="store_true", help="Verify actual scroll, Cancel, seek and fresh-scanning behavior")
    parser.add_argument("--compare-stack-scroll", action="store_true", help="Compare scroll with and without retaining Stack's owned surface")
    parser.add_argument("--verify-stack-stale-review", action="store_true", help="Check that a real old Review cannot apply after the source or primary changes")
    parser.add_argument("--verify-stack-trace", type=Path, nargs=2, metavar=("PROCESSOR", "TRACE"),
                        help="Report Android scheduler and FrameTimeline summaries for the live Stack scan")
    parser.add_argument("--stack-steady", choices=("play", "quick"),
                        help="Qualify the fixed playback scene before comparing it with the same scene during Quick")
    parser.add_argument("--sample-stack-host", nargs=2, metavar=("EMULATOR_PID", "ADB"),
                        help="Sample only the test emulator's host vCPU scheduler counters")
    parser.add_argument("--stack-host-stats", type=Path, help="Local scratch host scheduler samples for the trace")
    parser.add_argument("--direct-avc-low-cpu", action="store_true", help="Require all six P37 evidence hashes")
    parser.add_argument("--prepare-platform-workers", action="store_true", help="Stage the disposable platform-worker test")
    parser.add_argument("--compare-platform-workers", type=int, choices=[1, 5], help="Qualify whole-scan worker evidence")
    parser.add_argument("--prepare-image-surface", action="store_true", help="Stage the disposable ImageReader test")
    parser.add_argument("--compare-image-surface", choices=["matched", "conflicting"], help="Compare equal-frame ImageReader evidence")
    parser.add_argument("--surface-pairs", type=int, choices=[1, 2], default=1, help="Cold comparison pairs expected for this case")
    args = parser.parse_args()
    if args.launcher_only:
        launcher_only(args.launcher_only)
        return
    if args.prepare_optimized_play:
        prepare_optimized_play(args.directory)
        return
    if args.run_optimized_play:
        run_optimized_play(args.run_optimized_play)
        return
    if args.verify_wider_partial:
        verify_wider_partial(args.directory)
        return
    if args.prepare_complete_quick:
        prepare_complete_quick(args.directory)
        return
    if args.compare_complete_quick:
        compare_complete_quick(args.directory, args.compare_complete_quick)
        return
    if args.prepare_quick_profile:
        prepare_complete_quick(args.directory, stage_profile=True)
        return
    if args.verify_quick_profile:
        verify_quick_stage_profile(args.directory)
        return
    if args.prepare_quick_callbacks:
        prepare_complete_quick(args.directory, callbacks=True)
        return
    if args.compare_quick_callbacks:
        compare_quick_callbacks(args.directory, args.compare_quick_callbacks, args.callback_codec)
        return
    if args.cadence_fixtures or args.cut_holdout:
        generate_cadence_fixtures(args.directory, holdout=args.cut_holdout)
        return
    if args.edit_mix or args.edit_holdout:
        generate_edit_mix(args.directory, holdout=args.edit_holdout)
        return
    if args.prepare_direct_avc:
        prepare_direct_avc(args.directory)
        return
    if args.verify_direct_avc:
        verify_direct_avc(args.directory)
        return
    if args.prepare_direct_avc_android:
        prepare_direct_avc(args.directory, android=True)
        return
    if args.prepare_direct_avc_stack:
        prepare_direct_avc(args.directory, android=True, stack=True)
        return
    if args.luma_screen:
        luma_screen(args.directory, args.luma_screen)
        return
    if args.cold_cost_stage:
        cold_cost_stage(args.directory)
        return
    if args.frame_events_stage:
        frame_events_stage(args.directory)
        return
    if args.clue_benchmark:
        clue_benchmark(args.directory)
        return
    if args.frame_events_report:
        frame_events_report(args.directory.read_text(encoding="utf-8").splitlines())
        return
    if args.cold_cost_report:
        cold_cost_report(args.directory.read_text(encoding="utf-8").splitlines())
        return
    if args.verify_edge_apk:
        verify_edge_apk(args.directory)
        return
    if args.verify_direct_avc_stack:
        verify_direct_stack(args.directory)
        return
    if args.compare_stack_jank:
        compare_stack_jank(args.directory)
        return
    if args.compare_stack_scan:
        compare_stack_scan(args.directory)
        return
    if args.verify_stack_controls:
        verify_stack_controls(args.directory)
        return
    if args.compare_stack_scroll:
        compare_stack_scroll(args.directory)
        return
    if args.verify_stack_stale_review:
        verify_stack_stale_review(args.directory)
        return
    if args.sample_stack_host:
        sample_stack_host(args.directory, *args.sample_stack_host)
        return
    if args.stack_steady:
        check_stack_steady(args.directory, args.stack_steady)
        return
    if args.verify_stack_trace:
        verify_stack_trace(args.directory, *args.verify_stack_trace, host_stats=args.stack_host_stats)
        return
    if args.verify_direct_avc_android:
        verify_direct_avc_android(args.directory, baseline=args.verify_direct_avc_android == "pair",
                                  low_cpu=args.direct_avc_low_cpu)
        return
    if args.prepare_platform_workers:
        prepare_complete_quick(args.directory, platform_workers=True)
        return
    if args.compare_platform_workers:
        compare_complete_quick(args.directory, args.compare_platform_workers, platform_workers=True)
        return
    if args.prepare_image_surface:
        prepare_complete_quick(args.directory, image_reader=True)
        return
    if args.compare_image_surface:
        compare_image_surface(args.directory, args.compare_image_surface, args.surface_pairs)
        return
    if args.prepare_stack_flow:
        prepare_stack_flow(args.directory)
        return
    if args.verify_stack_flow:
        verify_stack_flow_receipt(args.directory, args.verify_stack_flow)
        return
    if args.prepare_wider_flow:
        prepare_stack_flow(args.directory, user_wider=True)
        return
    if args.verify_wider_flow:
        verify_user_wider(args.directory)
        return
    if args.prepare_review:
        prepare_review(args.directory)
        return
    if args.verify_review_receipt:
        verify_review_receipt(args.directory, args.verify_review_receipt)
        return
    if args.overlay_wider:
        if (os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"):
            parser.error("The Wider overlay is restricted to a disposable GitHub runner")
        expected = (Path(os.environ["GITHUB_WORKSPACE"]).resolve() / "greater-art-source/greater-art/app/src/main/"
                    "java/com/local/listentomusic/playback/StackPictureAlign.kt")
        if args.directory.resolve() != expected:
            parser.error("The Wider overlay expects the staged decoder source only")
        src = args.directory.read_text(encoding="utf-8")
        args.directory.write_text(wider_observation_source(src), encoding="utf-8")
        print("WIDER_OBSERVATION_OVERLAY=READY (disposable checkout only)")
        return
    if args.wider_fixtures:
        generate_wider_fixtures(args.directory)
        return
    if args.compare_workers:
        compare_workers(args.directory, args.hd)
        return
    if args.compare_routes:
        compare_routes(args.directory, args.compare_routes, args.route_case)
        return
    if args.compare_wider_playback:
        compare_wider_playback(args.directory, args.compare_wider_playback)
        return
    if (args.reference_only or args.companion_probe) and not args.hd:
        parser.error("Reference/companion route fixtures require --hd")
    if args.reference_only and args.companion_probe:
        parser.error("Choose either reference-only or companion-probe")
    if args.extend_wider_playback and not (args.hd and args.companion_probe):
        parser.error("Extended Wider playback requires the HD companion fixture")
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
    if args.companion_probe:
        delays = {"shift-500ms.mp4": DELAYED["shift-500ms.mp4"]}
    for i, (name, delay) in enumerate(delays.items()):
        encode(out / name, pictures(seed=6043 + i, count=delay) + source, profile)
        copied = decode_checked(out / name, source_frames + delay, profile)
        correct = mean_pixel_difference(decoded, copied[delay * GRID:])
        wrong = mean_pixel_difference(decoded[:-4 * GRID], copied[(delay + 4) * GRID:])
        if correct > 6 or wrong < 30:
            raise ValueError(f"{name}: fixture check failed (correct={correct:.2f}, wrong={wrong:.2f})")
        print(f"{name}: {delay / FPS:.3f}s shift, correct/wrong pixel difference={correct:.2f}/{wrong:.2f}")

    if args.companion_probe:
        edited = out / "edited-offsets.mp4"
        encode(edited, conflicting_pictures(source), profile)
        verify_conflict(decoded, decode_checked(edited, source_frames, profile))
        generate_playback(out, profile, extend=args.extend_wider_playback)
        return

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
