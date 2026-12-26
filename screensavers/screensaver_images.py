#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 OliPi Project

# screensaver_images.py


import json
import queue
import random
import threading
import time
from pathlib import Path

from PIL import Image, ImageOps, ImageDraw

try:
    from .images.providers.wikimedia import WikimediaProvider, THEMES
except ImportError:
    from images.providers.wikimedia import WikimediaProvider, THEMES

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
IMAGES_SOURCES = {
    "my_pictures": "My Pictures",
    "olipi_pictures": "OliPi Pictures",
    "wikimedia": "Wikimedia Commons",
}


def _local_image_entries(folder, source_name, stop_event=None):
    """Index local files without decoding them into memory."""
    folder = Path(folder).expanduser()
    items = []
    if not folder.is_dir():
        return items

    try:
        paths = sorted(folder.rglob("*"))
        for path in paths:
            if stop_event is not None and stop_event.is_set():
                break
            try:
                if path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS:
                    items.append((str(path), {
                        "title": "",
                        "artist": "",
                        "credit": "",
                        "license": "",
                        "license_url": "",
                        "source_page": str(path),
                        "source": source_name,
                    }))
            except OSError as exc:
                print(f"[PICTURES] Cannot inspect {path}: {exc}")
    except OSError as exc:
        print(f"[PICTURES] Cannot scan {folder}: {exc}")

    return items


# Metadata fields accepted from local sidecar JSON files.
_LOCAL_METADATA_FIELDS = {
    "title", "description", "artist", "credit", "copyright",
    "license", "license_url", "source_page", "date",
}


def _read_local_metadata(path, metadata, embedded=None, debug=False):
    """Merge sidecar JSON and embedded EXIF metadata into local metadata.

    Sidecar values have priority. EXIF only fills fields that are still empty.
    The sidecar convention is: picture.jpg.json (including the image suffix).
    """
    path = Path(path)
    result = dict(metadata or {})
    sidecar = Path(str(path) + ".json")

    if sidecar.is_file():
        try:
            data = json.loads(sidecar.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("sidecar root must be a JSON object")
            for key in _LOCAL_METADATA_FIELDS:
                value = data.get(key)
                if value is not None and str(value).strip():
                    result[key] = str(value).strip()
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            if debug:
                print(f"[PICTURES] Cannot read metadata {sidecar}: {exc}")

    # Embedded values were extracted from the already-open image during decode.
    # GPS and other location fields are intentionally ignored.
    for key, value in (embedded or {}).items():
        if value is not None and str(value).strip() and not result.get(key):
            result[key] = str(value).strip()

    # The filename is the final title fallback, after sidecar and EXIF.
    if not result.get("title"):
        result["title"] = path.name
    return result

def _fix_mojibake(value):
    """Repair common UTF-8 text decoded as Latin-1."""
    if not isinstance(value, str) or "Â" not in value:
        return value

    try:
        return value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value

class SaverImages:
    """Pictures screensaver combining local and optional online sources."""

    def __init__(
        self, core, theme="landscape", cache_dir=None, interval=30,
        max_images=20, fallback=None, sources=None,
        user_images_dir="~/my-pictures", info_duration=8,
        transition_duration=1.0,
        user_theme=None, user_theme_exclude=None,
    ):
        self.core = core
        if isinstance(theme, str):
            themes = (theme,)
        else:
            themes = tuple(theme)
        self.themes = tuple(dict.fromkeys(t for t in themes if t in THEMES))
        self.user_theme = tuple(user_theme or ())
        self.user_theme_exclude = tuple(user_theme_exclude or ())
        if not self.themes:
            self.themes = ("landscape",)
        self.interval = max(5.0, float(interval))
        self.max_images = max(1, min(30, int(max_images)))
        self._fallback = fallback # Optional fallback image used when all picture sources are empty.
        if sources is None:
            self.sources = set(IMAGES_SOURCES)
        elif isinstance(sources, str):
            self.sources = {sources}
        else:
            self.sources = set(sources)
        self.sources.intersection_update(IMAGES_SOURCES)
        self.user_images_dir = Path(user_images_dir).expanduser()
        self.olipi_images_dir = (Path(__file__).resolve().parent / "images" / "pictures")
        self.info_duration = max(1.0, float(info_duration))
        self.transition_duration = max(0.0, float(transition_duration))
        self._cache_dir = cache_dir

        # Bounded queue: only paths and metadata are queued, never decoded images.
        self._ready = queue.Queue(maxsize=16)
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._load_images,
            name="OliPiPicturesLoader",
            daemon=True,
        )

        self._images = []
        self._bag = []              # Image indexes not yet displayed in this cycle.
        self._last_index = None
        self._invalid_indices = set()
        self._current = None    # current display-sized PIL image
        self._previous = None   # previous display-sized image during crossfade
        self._metadata = {}
        self._next_change = 0.0
        self._transition_start = 0.0

        self._info_until = 0.0
        self._info_visible = False
        self._info_dirty = False
        self._info_font = core.get_font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 7)
        self._initial_draw_pending = True
        self._load_finished = threading.Event()
        self._load_checked = False

        self._status_message = None
        self._status_until = 0.0
        self._status_visible = False

        self._thread.start()

    def _publish_image(self, item):
        """Publish one image without blocking shutdown."""
        while not self._stop.is_set():
            try:
                self._ready.put(item, timeout=0.2)
                return True
            except queue.Full:
                continue
        return False

    def _load_images(self):
        published = 0

        try:
            if "my_pictures" in self.sources and not self._stop.is_set():
                local = _local_image_entries(
                    self.user_images_dir, "My Pictures", self._stop
                )
                if self.core.DEBUG:
                    print(f"[PICTURES] My Pictures: {len(local)} image(s)")

                for item in local:
                    if not self._publish_image(item):
                        return
                    published += 1

            if "olipi_pictures" in self.sources and not self._stop.is_set():
                local = _local_image_entries(
                    self.olipi_images_dir, "OliPi Pictures", self._stop
                )
                if self.core.DEBUG:
                    print(f"[PICTURES] OliPi Pictures: {len(local)} image(s)")

                for item in local:
                    if not self._publish_image(item):
                        return
                    published += 1

            if "wikimedia" in self.sources and not self._stop.is_set():
                online_count = 0

                for theme in self.themes:
                    if self._stop.is_set():
                        break

                    try:
                        provider = WikimediaProvider(
                            theme=theme,
                            width=self.core.width,
                            max_images=self.max_images,
                            cache_dir=self._cache_dir,
                            stop_event=self._stop,
                            custom_keywords=self.user_theme if theme == "user_theme" else None,
                            custom_excludes=self.user_theme_exclude if theme == "user_theme" else None,
                        )

                        theme_count = 0

                        for item in provider.load():
                            if not self._publish_image(item):
                                return

                            published += 1
                            online_count += 1
                            theme_count += 1

                        if provider.search_failed:
                            self._status_message = self.core.t("info_pictures_wikimedia_failed")
                            self._status_until = time.monotonic() + 8.0

                        if self.core.DEBUG:
                            print(
                                f"[PICTURES] Wikimedia {theme}: "
                                f"{theme_count} image(s)"
                            )

                    except Exception as exc:
                        print(
                            f"[PICTURES] Wikimedia unavailable ({theme}): {exc}"
                        )

                if self.core.DEBUG:
                    print(
                        f"[PICTURES] Wikimedia total: {online_count} image(s)"
                    )

            # Fallback only when no selected source provided an image.
            if published == 0 and not self._stop.is_set():
                if self.core.DEBUG:
                    print(
                        "[PICTURES] No image from selected sources; "
                        "trying OliPi Pictures"
                    )

                local = _local_image_entries(
                    self.olipi_images_dir, "OliPi Pictures", self._stop
                )

                for item in local:
                    if not self._publish_image(item):
                        return
                    published += 1

            if published == 0 and self._fallback and not self._stop.is_set():
                fallback_path = Path(self._fallback).expanduser()

                if fallback_path.is_file():
                    item = (str(fallback_path), {
                        "title": fallback_path.name,
                        "source": "Fallback",
                    })
                    if self._publish_image(item):
                        published += 1

                    if self.core.DEBUG:
                        print(f"[PICTURES] Using fallback image: {fallback_path}")

            if self.core.DEBUG:
                print(f"[PICTURES] Ready: {published} image(s)")

        except Exception as exc:
            print(f"[PICTURES] {exc}")

        finally:
            self._load_finished.set()

    def _decode_image(self, path, metadata):
        """Decode one file, extract local metadata, and reduce its size."""
        embedded = {}
        with Image.open(path) as source:
            source.seek(0)  # first frame for GIF
            frame = ImageOps.fit(
                source.convert("RGB"),
                (self.core.width, self.core.height),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )

            # Wikimedia already supplies authoritative metadata and its own
            # JSON cache. Only extract EXIF for local images.
            if metadata.get("source") != "Wikimedia Commons":
                try:
                    exif = source.getexif()
                    exif_ifd = {}
                    try:
                        exif_ifd = exif.get_ifd(0x8769)  # Exif IFD
                    except (AttributeError, KeyError, TypeError, ValueError):
                        pass
                    embedded = {
                        "title": exif.get(270),
                        "artist": exif.get(315),
                        "copyright": _fix_mojibake(exif.get(33432)),
                        "date": exif_ifd.get(36867) or exif.get(306),
                    }
                except (OSError, ValueError, TypeError) as exc:
                    if self.core.DEBUG:
                        print(f"[PICTURES] Cannot read EXIF from {path}: {exc}")

        # Local images may have a companion .json file and/or EXIF.
        if metadata.get("source") == "Wikimedia Commons":
            return frame, metadata

        local_metadata = _read_local_metadata(
            path, metadata, embedded=embedded, debug=bool(self.core.DEBUG)
        )
        return frame, local_metadata

    def _next_image_index(self):
        """Return the next image index using a shuffled cycle."""
        if not self._bag:
            candidates = [
                index
                for index in range(len(self._images))
                if index not in self._invalid_indices
            ]

            if self._last_index in candidates and len(candidates) > 1:
                candidates.remove(self._last_index)

            random.shuffle(candidates)
            self._bag = candidates

        if not self._bag:
            return None

        return self._bag.pop()


    def _show_current(self, start_transition=True):
        """Load the next valid image. Return True when an image was loaded."""
        while True:
            index = self._next_image_index()

            if index is None:
                return False

            path, metadata = self._images[index]

            try:
                frame, metadata = self._decode_image(path, metadata)
            except Exception as exc:
                self._invalid_indices.add(index)
                print(f"[PICTURES] Cannot load {path}: {exc}")
                continue

            now = time.monotonic()

            if (
                start_transition
                and self._current is not None
                and self.transition_duration > 0
            ):
                self._previous = self._current
                self._transition_start = now
            else:
                self._previous = None
                self._transition_start = 0.0

            self._current = frame
            self._metadata = metadata
            self._last_index = index

            if self.core.DEBUG:
                artist = metadata.get("artist") or metadata.get("credit") or "Unknown author"
                license_name = metadata.get("license") or "License not specified"
                copyright_text = metadata.get("copyright") or ""

                print(
                    f"[PICTURES] {metadata.get('title', '')} | "
                    f"{metadata.get('source', '')} | {artist} | "
                    f"{copyright_text} | {license_name}"
                )

            return True

    def update(self):
        """
        Non-blocking update.

        Return True only when draw()/refresh() is needed: initial black screen,
        a new picture, an active transition frame, or an INFO overlay change.
        """
        now = time.monotonic()
        redraw = False

        if self._initial_draw_pending:
            self._initial_draw_pending = False
            redraw = True

        # Collect all currently available images from the loader.
        added = False

        while True:
            try:
                item = self._ready.get_nowait()
            except queue.Empty:
                break

            index = len(self._images)
            self._images.append(item)
            self._bag.append(index)
            added = True

        if added:
            # Shuffle only images that have not yet been displayed.
            random.shuffle(self._bag)

            # Start immediately when the first image becomes available.
            if self._current is None:
                if self._show_current(start_transition=False):
                    self._next_change = now + self.interval
                    redraw = True

        if self._load_finished.is_set() and self._ready.empty():
            self._load_checked = True

        # Normal slideshow rotation.
        if self._current is not None and now >= self._next_change:
            if self._show_current(start_transition=True):
                redraw = True

            self._next_change = now + self.interval

        elif self._images and now >= self._next_change:
            if self._show_current(start_transition=True):
                redraw = True

            self._next_change = now + self.interval

        # Keep drawing only while the crossfade is in progress.
        if self._previous is not None:
            if now - self._transition_start >= self.transition_duration:
                self._previous = None
                redraw = True
            else:
                redraw = True

        info_visible = now < self._info_until
        if info_visible != self._info_visible:
            self._info_visible = info_visible
            redraw = True

        if self._info_dirty:
            self._info_dirty = False
            redraw = True

        status_visible = (
            self._status_message is not None
            and now < self._status_until
        )

        if status_visible != self._status_visible:
            self._status_visible = status_visible
            redraw = True

        return redraw

    def show_info(self, duration=None):
        """Show attribution on the next draw; call from the KEY_INFO handler."""
        self._info_until = time.monotonic() + (
            self.info_duration
            if duration is None
            else max(1.0, float(duration))
        )
        self._info_dirty = True

    def _draw_info(self):
        core = self.core
        meta = self._metadata
        source = meta.get("source", core.t("info_unknown_source"))
        lines = [
            source,
            meta.get("title", ""),
        ]

        artist = meta.get("artist") or meta.get("credit")
        copyright_text = meta.get("copyright")
        license_name = meta.get("license")

        if artist:
            lines.append(artist)

        if copyright_text:
            lines.append(copyright_text)

        if license_name:
            lines.append(license_name)

        draw = ImageDraw.Draw(core.image)
        font = self._info_font
        lines = [str(line).strip() for line in lines if line and str(line).strip()]
        line_height = max(10,draw.textbbox((0, 0), "Ag", font=font)[3] + 3,)
        margin = 5
        lines = lines[:max(1, (core.height - 2 * margin) // line_height)]
        panel_h = min(core.height, len(lines) * line_height + 2 * margin)
        y = core.height - panel_h

        draw.rectangle(
            (0, y, core.width, core.height),
            fill=(0, 0, 0),
        )
        y += margin
        for line in lines:
            text = str(line)
            while (
                text
                and draw.textbbox((0, 0), text, font=font)[2]
                > core.width - 2 * margin
            ):
                text = text[:-1]
            draw.text(
                (margin, y),
                text,
                font=font,
                fill=(235, 235, 235),
            )
            y += line_height

    def draw(self):
        core = self.core
        core.draw.rectangle(
            (0, 0, core.width, core.height),
            fill=(0, 0, 0),
        )

        if self._current is not None:
            if self._previous is not None:
                elapsed = time.monotonic() - self._transition_start
                alpha = min(
                    1.0,
                    max(0.0, elapsed / self.transition_duration),
                )
                frame = Image.blend(
                    self._previous,
                    self._current,
                    alpha,
                )
                core.image.paste(frame, (0, 0))
            else:
                core.image.paste(self._current, (0, 0))

        if self._info_visible and self._current is not None:
            self._draw_info()

        if self._status_visible and self._status_message:
            draw = ImageDraw.Draw(core.image)
            font = self._info_font

            text = self._status_message
            bbox = draw.textbbox((0, 0), text, font=font)

            text_width = bbox[2] - bbox[0]
            text_height = bbox[3] - bbox[1]

            x = (core.width - text_width) // 2
            y = (core.height - text_height) // 2

            margin = 8

            draw.rectangle(
                (
                    x - margin,
                    y - margin,
                    x + text_width + margin,
                    y + text_height + margin,
                ),
                fill=(0, 0, 0),
            )

            draw.text(
                (x - bbox[0], y - bbox[1]),
                text,
                font=font,
                fill=(235, 235, 235),
            )

    def close(self):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)

        self._current = None
        self._previous = None
        self._images.clear()
