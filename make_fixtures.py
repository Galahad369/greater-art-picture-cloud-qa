"""Make only generated H.264 pictures; this tool never reads local media."""
import argparse
import json
from pathlib import Path
import random
import subprocess


FPS = 24
SECONDS = 36
SOURCE_FRAMES = FPS * SECONDS
SIDE = 16
GRID = SIDE * SIDE
DELAYED = {"shift-500ms.mp4": FPS // 2, "shift-27s.mp4": FPS * 27}


def pictures(seed, count):
    rng = random.Random(seed)
    scenes = (bytes(rng.randrange(40, 216) for _ in range(GRID))
              for _ in range((count + 3) // 4))
    return b"".join(scene * 4 for scene in scenes)[:count * GRID]


def encode(path, raw):
    if len(raw) % GRID:
        raise ValueError("Pictures must be complete")
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-n",
        "-f", "rawvideo", "-pixel_format", "gray", "-video_size", "16x16",
        "-framerate", str(FPS), "-i", "pipe:0", "-an",
        "-filter_threads", "1", "-vf", "scale=320:192:flags=neighbor,format=yuv420p",
        "-c:v", "libx264", "-threads", "1", "-profile:v", "baseline", "-crf", "16",
        "-g", "48", "-keyint_min", "48", "-sc_threshold", "0", "-movflags", "+faststart",
        str(path),
    ], input=raw, check=True, timeout=60)


def decode_checked(path, count):
    info = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
        "-show_entries", "stream=codec_name,width,height,avg_frame_rate,nb_read_packets",
        "-of", "json", str(path),
    ], timeout=20))
    stream, = info["streams"]
    expected = {"codec_name": "h264", "width": 320, "height": 192,
                "avg_frame_rate": "24/1", "nb_read_packets": str(count)}
    if stream != expected:
        raise ValueError(f"{path.name}: wrong codec, size, rate or packet count: {stream}")
    raw = subprocess.check_output([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-threads", "1",
        "-i", str(path), "-map", "0:v:0", "-an", "-filter_threads", "1",
        "-vf", "extractplanes=y,scale=16:16:flags=neighbor",
        "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1",
    ], timeout=60)
    if len(raw) != count * GRID:
        raise ValueError(f"{path.name}: decoded picture count did not agree")
    return raw


def mean_pixel_difference(a, b):
    if not a or len(a) != len(b):
        raise ValueError("Mismatch in decoded picture spans")
    return sum(abs(x - y) for x, y in zip(a, b, strict=True)) / len(a)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="A new directory for the four generated MP4s")
    out = parser.parse_args().directory
    out.mkdir()

    source = pictures(seed=1907, count=SOURCE_FRAMES)
    encode(out / "reference.mp4", source)
    decoded = decode_checked(out / "reference.mp4", SOURCE_FRAMES)
    for i, (name, delay) in enumerate(DELAYED.items()):
        encode(out / name, pictures(seed=6043 + i, count=delay) + source)
        copied = decode_checked(out / name, SOURCE_FRAMES + delay)
        correct = mean_pixel_difference(decoded, copied[delay * GRID:])
        wrong = mean_pixel_difference(decoded[:-4 * GRID], copied[(delay + 4) * GRID:])
        if correct > 6 or wrong < 30:
            raise ValueError(f"{name}: fixture check failed (correct={correct:.2f}, wrong={wrong:.2f})")
        print(f"{name}: {delay / FPS:.3f}s shift, correct/wrong pixel difference={correct:.2f}/{wrong:.2f}")

    encode(out / "unrelated.mp4", pictures(seed=4419, count=SOURCE_FRAMES))
    unrelated = decode_checked(out / "unrelated.mp4", SOURCE_FRAMES)
    difference = mean_pixel_difference(decoded, unrelated)
    if difference < 30:
        raise ValueError("The negative control is not unrelated")
    print(f"unrelated.mp4: same-time pixel difference={difference:.2f}; four generated clips verified")


if __name__ == "__main__":
    main()
