#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 OliPi Project

"""NASA video screensaver.

No API key and no third-party Python package are required.
Requires the ffmpeg executable.

Public interface:
    saver = SaverVideo(core, query="earth from space")
    saver.update()
    saver.draw()
    saver.close()
"""

import hashlib
import json
import queue
import shutil
import subprocess
import threading
import urllib.parse
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


NASA_API = "https://images-api.nasa.gov"


def _request_json(url, timeout=30):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "OliPi/0.1 (screensaver)"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class SaverVideo:
    """Fetch one NASA video, cache it, and decode frames in a worker."""

    def __init__(
        self,
        core,
        query="earth from space",
        fps=None,
        cache_dir=None,
    ):
        self.core = core
        self.query = query
        default_fps = getattr(core, "TARGET_FPS", 15)
        self.fps = max(1, min(30, int(default_fps if fps is None else fps)))
        self.width = int(core.width)
        self.height = int(core.height)

        base = Path(cache_dir) if cache_dir else (
            Path.home() / ".cache" / "olipi" / "screensaver" / "video"
        )
        self.cache_dir = base
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        self._frames = queue.Queue(maxsize=1)
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._worker,
            name="OliPiVideoDecoder",
            daemon=True,
        )
        self._current = None
        self._metadata = {}
        self._process = None
        self._thread.start()

    def _find_video(self):
        params = urllib.parse.urlencode({
            "q": self.query,
            "media_type": "video",
            "page_size": 30,
        })
        result = _request_json(f"{NASA_API}/search?{params}")
        items = result.get("collection", {}).get("items", [])

        for item in items:
            if self._stop.is_set():
                return None, None

            data = (item.get("data") or [{}])[0]
            nasa_id = data.get("nasa_id")
            if not nasa_id:
                continue

            manifest = _request_json(
                f"{NASA_API}/asset/{urllib.parse.quote(nasa_id, safe='')}"
            )
            assets = manifest.get("collection", {}).get("items", [])

            mp4_urls = []

            for entry in assets:
                href = entry.get("href", "")

                if not href.lower().split("?")[0].endswith(".mp4"):
                    continue

                href = href.replace("http://", "https://", 1)

                # Encode spaces and other unsafe URL characters
                parsed = urllib.parse.urlsplit(href)
                href = urllib.parse.urlunsplit((
                    parsed.scheme,
                    parsed.netloc,
                    urllib.parse.quote(
                        urllib.parse.unquote(parsed.path),
                        safe="/:@!$&'()*+,;=-._~"
                    ),
                    parsed.query,
                    parsed.fragment,
                ))

                mp4_urls.append(href)

            if not mp4_urls:
                continue

            # Prefer a rendition with a useful size; avoid original where possible.
            mp4_urls.sort(key=lambda url: (
                "~large" not in url.lower(),
                "~orig" in url.lower(),
            ))
            return data, mp4_urls[0]

        raise RuntimeError(f"No MP4 video found for '{self.query}'")

    def _download(self, data, url):
        nasa_id = data["nasa_id"]
        digest = hashlib.sha1(nasa_id.encode("utf-8")).hexdigest()[:16]
        video_path = self.cache_dir / f"{digest}.mp4"
        metadata_path = self.cache_dir / f"{digest}.json"

        metadata = {
            "nasa_id": nasa_id,
            "title": data.get("title", nasa_id),
            "description": data.get("description", ""),
            "center": data.get("center", ""),
            "photographer": data.get("photographer", ""),
            "date_created": data.get("date_created", ""),
            "source": "NASA Image and Video Library",
            "source_page": f"https://images.nasa.gov/details/{nasa_id}",
            "asset_url": url,
        }

        if not video_path.exists():
            print(f"[VIDEO] Downloading: {metadata['title']}")
            request = urllib.request.Request(
                url,
                headers={"User-Agent": "OliPi/0.1 (screensaver)"},
            )
            temp_path = video_path.with_suffix(".download")
            with urllib.request.urlopen(request, timeout=90) as response:
                with temp_path.open("wb") as output:
                    shutil.copyfileobj(response, output)
            temp_path.replace(video_path)

        metadata_path.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self._metadata = metadata
        return video_path

    def _prepare_video(self, video_path):
        """Create and cache a screen-sized H.264 video."""
        if not shutil.which("ffmpeg"):
            raise RuntimeError("ffmpeg is not installed (sudo apt install ffmpeg)")

        output_path = self.cache_dir / (
            f"{video_path.stem}_{self.width}x{self.height}_{self.fps}fps.mp4"
        )

        if output_path.exists() and output_path.stat().st_size > 0:
            print(f"[VIDEO] Using cached optimized video: {output_path.name}")
            return output_path

        temp_path = output_path.with_name(
            output_path.stem + ".tmp.mp4"
        )

        vf = (
            f"fps={self.fps},"
            f"scale={self.width}:{self.height}:"
            "force_original_aspect_ratio=increase,"
            f"crop={self.width}:{self.height}"
        )

        command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel", "error",
            "-y",
            "-i", str(video_path),
            "-map", "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-vf", vf,
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-crf", "23",
            "-profile:v", "baseline",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(temp_path),
        ]

        try:
            print(
                f"[VIDEO] Preparing {self.width}x{self.height} "
                f"at {self.fps} FPS..."
            )

            subprocess.run(
                command,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=600,
            )

            temp_path.replace(output_path)

            print(f"[VIDEO] Optimized video ready: {output_path.name}")

        except Exception:
            temp_path.unlink(missing_ok=True)
            raise

        return output_path

    def _start_ffmpeg(self, video_path):
        if not shutil.which("ffmpeg"):
            raise RuntimeError("ffmpeg is not installed (sudo apt install ffmpeg)")

        command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel", "error",
            "-nostdin",
            "-stream_loop", "-1",

            # Raspberry Pi hardware H.264 decoder
            "-c:v", "h264_v4l2m2m",

            # Respect the original video playback speed
            "-re",

            "-i", str(video_path),
            "-an",
            "-pix_fmt", "rgb24",
            "-f", "rawvideo",
            "pipe:1",
        ]

        self._process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )

    def _read_exact(self, size):
        data = bytearray()
        while len(data) < size and not self._stop.is_set():
            chunk = self._process.stdout.read(size - len(data))
            if not chunk:
                return None
            data.extend(chunk)
        return bytes(data) if len(data) == size else None

    def _publish_frame(self, frame):
        try:
            self._frames.put_nowait(frame)
        except queue.Full:
            try:
                self._frames.get_nowait()
            except queue.Empty:
                pass
            try:
                self._frames.put_nowait(frame)
            except queue.Full:
                pass

    def _worker(self):
        try:
            data, url = self._find_video()
            if data is None or self._stop.is_set():
                return

            video_path = self._download(data, url)
            if self._stop.is_set():
                return

            video_path = self._prepare_video(video_path)
            if self._stop.is_set():
                return

            self._start_ffmpeg(video_path)
            print(f"[VIDEO] Ready: {self._metadata.get('title', '')}")

            frame_size = self.width * self.height * 3
            while not self._stop.is_set():
                raw = self._read_exact(frame_size)
                if raw is None:
                    if self._stop.is_set():
                        break
                    raise RuntimeError("FFmpeg stopped while decoding video")
                frame = Image.frombytes("RGB", (self.width, self.height), raw)
                self._publish_frame(frame)

        except Exception as exc:
            print(f"[VIDEO] {exc}")

        finally:
            self._stop_process()

    def _stop_process(self):
        process = self._process
        self._process = None
        if process is not None:
            try:
                if process.stdout:
                    process.stdout.close()
            except Exception:
                pass
            try:
                process.terminate()
                process.wait(timeout=2)
            except Exception:
                try:
                    process.kill()
                    process.wait(timeout=1)
                except Exception:
                    pass

    def update(self):
        """Take the newest decoded frame without blocking the render loop."""
        newest = None
        while True:
            try:
                newest = self._frames.get_nowait()
            except queue.Empty:
                break
        if newest is not None:
            self._current = newest

    def draw(self):
        """Paste the current decoded frame into core.image."""
        core = self.core
        if self._current is None:
            core.draw.rectangle(
                (0, 0, core.width, core.height),
                fill=core.COLOR_BG,
            )
            return

        if self._current.size != (core.width, core.height):
            frame = self._current.resize(
                (core.width, core.height),
                Image.Resampling.BILINEAR,
            )
        else:
            frame = self._current

        core.image.paste(frame, (0, 0))

        # Minimal source credit overlay on sufficiently large displays.
        if core.height >= 100 and self._metadata:
            title = self._metadata.get("title", "NASA")
            text = f"NASA · {title}"[:90]
            draw = ImageDraw.Draw(core.image)
            font = ImageFont.load_default()
            bbox = draw.textbbox((0, 0), text, font=font)
            strip_h = bbox[3] - bbox[1] + 6
            y = core.height - strip_h
            draw.rectangle((0, y, core.width, core.height), fill=(0, 0, 0))
            draw.text((3, y + 3), text, font=font, fill=(235, 235, 235))

    def close(self):
        self._stop.set()
        self._stop_process()
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)
