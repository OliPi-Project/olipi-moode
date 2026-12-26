#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 OliPi Project

"""Wikimedia provider returning file paths, not decoded PIL images."""

import hashlib
import html
import json
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from PIL import Image

COMMONS_API = "https://commons.wikimedia.org/w/api.php"
COMMONS_USER_AGENT = "OliPi/0.1 (https://github.com/OliPi-Project)"

THEMES = {
    "landscape": ("nature landscape",),
    "animals": ("wildlife animal",),
    "ocean": ("ocean", "underwater", "sea"),
    "space": ("nebula", "galaxies", "stars", "supernova", "milky-way"),
    "user_theme": (),
}

THEME_EXCLUDES = {
    "animals": ("ghillie",),
    "ocean": ("diving", "hms"),
    "art": ("video", "game", "diagram", "explanation"),
}

# Wikimedia cache policy.
IMAGE_HISTORY_TTL = 30 * 86400
SEARCH_INTERVAL = 24 * 3600
SEARCH_RETRY_INTERVAL = 1800


def _clean_html(value):
    value = re.sub(r"<[^>]+>", " ", str(value or ""))
    return html.unescape(" ".join(value.split()))


def _request_json(url, timeout=25, retries=5, stop_event=None):
    request = urllib.request.Request(
        url, headers={"User-Agent": COMMONS_USER_AGENT, "Accept": "application/json"}
    )

    for attempt in range(retries):
        if stop_event is not None and stop_event.is_set():
            return {}

        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = json.loads(response.read().decode("utf-8"))

            # Retry temporary Wikimedia API search errors.
            error = data.get("error", {})
            if (
                error.get("code") != "cirrussearch-too-busy-error"
                or attempt == retries - 1
            ):
                return data

            delay = min(5 * (2 ** attempt), 120)
            print(
                f"[PICTURES] Wikimedia search busy, "
                f"retry {attempt + 1}/{retries - 1} in {delay}s"
            )

            if stop_event is not None:
                if stop_event.wait(delay):
                    return {}
            else:
                time.sleep(delay)

        except urllib.error.HTTPError as exc:
            if exc.code not in (429, 503) or attempt == retries - 1:
                raise

            retry_after = exc.headers.get("Retry-After")
            delay = 5 * (2 ** attempt)

            if retry_after:
                try:
                    delay = max(delay, int(retry_after))
                except ValueError:
                    try:
                        date = parsedate_to_datetime(retry_after)
                        delay = max(
                            delay,
                            (date - datetime.now(timezone.utc)).total_seconds(),
                        )
                    except (ValueError, TypeError):
                        pass

            delay = min(max(1, delay), 120)
            print(f"[PICTURES] Wikimedia HTTP {exc.code}, retry in {delay:.0f}s")

            if stop_event is not None:
                if stop_event.wait(delay):
                    return {}
            else:
                time.sleep(delay)

    return {}


class WikimediaProvider:
    def __init__(
        self, theme="landscape", width=320, max_images=20,
        cache_dir=None, stop_event=None, cache_ttl=IMAGE_HISTORY_TTL,
        custom_keywords=None, custom_excludes=None,
    ):
        self.theme = theme if theme in THEMES else "landscape"
        self.width = max(1, int(width))
        self.max_images = max(1, min(30, int(max_images)))
        self.stop_event = stop_event

        if self.theme == "user_theme":
            self.keywords = tuple(custom_keywords or ())
            self.excludes = tuple(custom_excludes or ())
        else:
            self.keywords = THEMES[self.theme]
            self.excludes = THEME_EXCLUDES.get(self.theme, ())

        base = Path(cache_dir).expanduser() if cache_dir else (
            Path.home() / ".cache" / "olipi" / "screensaver" / "pictures"
        )
        self.cache_dir = base / self.theme
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cache_ttl = max(3600, float(cache_ttl))
        self.search_interval = SEARCH_INTERVAL
        self.search_retry_interval = SEARCH_RETRY_INTERVAL
        self.search_failed = False

    def _stopped(self):
        return self.stop_event is not None and self.stop_event.is_set()

    def _history_path(self):
        return self.cache_dir / "history.json"

    def _search_path(self):
        return self.cache_dir / "last_search.json"


    def _load_last_search(self):
        path = self._search_path()

        if not path.is_file():
            return None

        try:
            data = json.loads(path.read_text(encoding="utf-8"))

            if isinstance(data, dict):
                # Support the previous format containing only a timestamp.
                if "success" not in data:
                    data["success"] = True

                return data

        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            print(f"[PICTURES] Cannot read Wikimedia search date: {exc}")

        return None


    def _save_last_search(self, success=True):
        path = self._search_path()
        temp_path = path.with_suffix(".tmp")

        try:
            data = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "success": bool(success),
            }

            temp_path.write_text(
                json.dumps(data, indent=2),
                encoding="utf-8",
            )
            temp_path.replace(path)

        except OSError as exc:
            print(f"[PICTURES] Cannot save Wikimedia search date: {exc}")
            temp_path.unlink(missing_ok=True)



    def _search_is_due(self, cache_count):
        """Determine whether a Wikimedia search is due."""

        data = self._load_last_search()

        if not data:
            return "due"

        timestamp = data.get("timestamp")

        if not timestamp:
            return "due"

        try:
            searched_at = datetime.fromisoformat(
                timestamp.replace("Z", "+00:00")
            )

            if searched_at.tzinfo is None:
                searched_at = searched_at.replace(tzinfo=timezone.utc)

            age = (
                datetime.now(timezone.utc) - searched_at
            ).total_seconds()

            # A future timestamp is invalid.
            if age < 0:
                return "due"

            success = data.get("success", True)

            # Failed searches or incomplete caches use the shorter retry interval.
            if not success or cache_count < self.max_images:
                interval = self.search_retry_interval
                state = "retry_pending"
            else:
                interval = self.search_interval
                state = "up_to_date"

            remaining = max(0, interval - age)

            print(
                f"[PICTURES] Last search: {age:.0f}s ago | "
                f"Cache: {cache_count}/{self.max_images} | "
                f"Success: {success}"
            )

            if age >= interval:
                return "due"

            if state == "retry_pending":
                print(
                    f"[PICTURES] Retry pending: "
                    f"{remaining / 60:.0f} min remaining"
                )

            return state

        except (ValueError, TypeError):
            return "due"


    def _load_history(self):
        """Load download history indexed by Wikimedia file title."""
        path = self._history_path()

        if not path.is_file():
            return {}

        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            print(f"[PICTURES] Cannot read Wikimedia history: {exc}")

        return {}

    def _save_history(self, history):
        """Save history atomically."""
        path = self._history_path()
        temp_path = path.with_suffix(".tmp")

        try:
            temp_path.write_text(
                json.dumps(history, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp_path.replace(path)
        except OSError as exc:
            print(f"[PICTURES] Cannot save Wikimedia history: {exc}")
            temp_path.unlink(missing_ok=True)

    def _is_recent(self, timestamp):
        """Return True if an image was downloaded within the cache TTL."""
        if not timestamp:
            return False

        try:
            downloaded_at = datetime.fromisoformat(
                timestamp.replace("Z", "+00:00")
            )
            if downloaded_at.tzinfo is None:
                downloaded_at = downloaded_at.replace(tzinfo=timezone.utc)

            age = (
                datetime.now(timezone.utc) - downloaded_at
            ).total_seconds()

            return 0 <= age < self.cache_ttl

        except (ValueError, TypeError):
            return False

    def _cached_images(self):
        """Return at most max_images cached images, keeping the newest ones."""
        items = []

        for path in self.cache_dir.glob("*.jpg"):
            if self._stopped():
                break

            meta_path = path.with_suffix(".json")

            try:
                metadata = (
                    json.loads(meta_path.read_text(encoding="utf-8"))
                    if meta_path.exists()
                    else {}
                )

                cached_at = metadata.get("cached_at")

                try:
                    if cached_at:
                        date = datetime.fromisoformat(
                            cached_at.replace("Z", "+00:00")
                        )
                        if date.tzinfo is None:
                            date = date.replace(tzinfo=timezone.utc)
                        timestamp = date.timestamp()
                    else:
                        timestamp = path.stat().st_mtime
                except (ValueError, TypeError, OSError):
                    timestamp = path.stat().st_mtime

                items.append((timestamp, str(path), metadata))

            except Exception as exc:
                print(f"[PICTURES] Ignoring Wikimedia metadata {meta_path.name}: {exc}")

        # Keep the most recently cached images.
        items.sort(key=lambda item: item[0], reverse=True)
        kept = items[:self.max_images]
        removed = items[self.max_images:]

        for _, path, _ in removed:
            try:
                Path(path).unlink(missing_ok=True)
                Path(path).with_suffix(".json").unlink(missing_ok=True)
            except OSError as exc:
                print(f"[PICTURES] Cannot remove old cache image {path}: {exc}")

        if removed:
            print(
                f"[PICTURES] Cache limit: removed {len(removed)} old image(s)"
            )

        return [(path, metadata) for _, path, metadata in kept]

    def _search(self):
        quality_filter = (
            "haswbstatement:"
            "P6731=Q6998859"
            "|P6731=Q63348049"
        )

        keywords = self.keywords
        excludes = self.excludes

        if not keywords:
            return []

        queries = []

        for keyword in keywords:
            query = f"filetype:bitmap {quality_filter} {keyword}"

            for excluded in excludes:
                query += f" -{excluded}"

            queries.append(query)

        params = {
            "action": "query",
            "format": "json",
            "generator": "search",
            "gsrsearch": " OR ".join(queries),
            "gsrnamespace": 6,
            "gsrlimit": 500,
            "gsrsort": "relevance",
            "prop": "imageinfo",
            "iiprop": "url|timestamp|extmetadata",
            "iiurlwidth": max(800, self.width * 2),
        }

        url = COMMONS_API + "?" + urllib.parse.urlencode(params)
        try:
            data = _request_json(url, stop_event=self.stop_event)
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            if not self._stopped():
                print(f"[PICTURES] Wikimedia search failed: {exc}")
            return None

        if self._stopped():
            return None

        if "error" in data:
            print(f"[PICTURES] Wikimedia API error: {data['error']}")
            return None

        query = data.get("query", {})
        pages = list(query.get("pages", {}).values())

        if not pages:
            print("[PICTURES] Wikimedia search returned no images.")

        return pages

    def _download_images(self, history, cached_titles, cached_paths, available_slots):
        """Download new images without exceeding the cache limit."""

        # Fill an incomplete cache, otherwise replace one image.
        target_count = available_slots if available_slots > 0 else 1

        print(
            f"[PICTURES] Searching Wikimedia Commons: "
            f"{self.theme} (up to {target_count} image(s))"
        )

        pages = self._search()

        if pages is None:
            self.search_failed = True
            if not self._stopped():
                self._save_last_search(success=False)
            return

        if self._stopped():
            return

        # A successful API search starts a new refresh period.
        self._save_last_search(success=True)

        # Avoid always selecting the first relevant results.
        random.shuffle(pages)

        downloaded_count = 0

        for page in pages:
            if self._stopped():
                return

            info_list = page.get("imageinfo") or []
            if not info_list:
                continue

            info = info_list[0]
            thumb_url = info.get("thumburl") or info.get("url")

            if not thumb_url:
                continue

            title = page.get("title", "Wikimedia Commons image")

            digest = hashlib.sha1(title.encode("utf-8")).hexdigest()[:16]
            image_path = self.cache_dir / f"{digest}.jpg"
            image_key = str(image_path)

            already_cached = (
                title in cached_titles or image_key in cached_paths
            )

            # Never download an image that is already in the cache.
            if already_cached:
                continue

            # Avoid images downloaded during the last 30 days.
            if self._is_recent(history.get(title)):
                continue

            ext = info.get("extmetadata") or {}

            metadata = {
                "title": title,
                "description": _clean_html(
                    ext.get("ImageDescription", {}).get("value", "")
                ),
                "artist": _clean_html(
                    ext.get("Artist", {}).get("value", "")
                ),
                "credit": _clean_html(
                    ext.get("Credit", {}).get("value", "")
                ),
                "copyright": _clean_html(
                    ext.get("Copyright", {}).get("value", "")
                ),
                "license": _clean_html(
                    ext.get("LicenseShortName", {}).get("value", "")
                ),
                "license_url": ext.get("LicenseUrl", {}).get("value", ""),
                "source_page": info.get("descriptionurl", ""),
                "source": "Wikimedia Commons",
                "timestamp": info.get("timestamp", ""),
            }

            temp_path = image_path.with_suffix(".download")

            try:
                request = urllib.request.Request(
                    thumb_url,
                    headers={"User-Agent": COMMONS_USER_AGENT},
                )

                with urllib.request.urlopen(request, timeout=40) as response:
                    payload = response.read()

                if self._stopped():
                    return

                temp_path.write_bytes(payload)

                with Image.open(temp_path) as source:
                    source.verify()

                if self._stopped():
                    return

                temp_path.replace(image_path)

                now = datetime.now(timezone.utc).isoformat()
                metadata["cached_at"] = now

                image_path.with_suffix(".json").write_text(
                    json.dumps(metadata, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

                history[title] = now
                self._save_history(history)

                cached_titles.add(title)
                cached_paths.add(image_key)

                downloaded_count += 1

                # Publish the new image immediately.
                yield image_key, metadata

                if downloaded_count >= target_count:
                    break

            except Exception as exc:
                print(f"[PICTURES] Download failed for {title}: {exc}")

            finally:
                temp_path.unlink(missing_ok=True)

        if downloaded_count:
            print(
                f"[PICTURES] {self.theme}: "
                f"{downloaded_count} new image(s) downloaded"
            )
        else:
            print(
                f"[PICTURES] {self.theme}: "
                f"no new eligible images found"
            )

    def load(self):
        """Yield cached images first, followed by new eligible images."""
        cached = self._cached_images()
        history = self._load_history()

        cached_titles = set()
        cached_paths = set()

        # Publish existing images immediately.
        for path, metadata in cached:
            if self._stopped():
                return

            cached_paths.add(path)

            title = metadata.get("title")
            if title:
                cached_titles.add(title)

                # Migrate existing cache entries into download history.
                if title not in history:
                    cached_at = metadata.get("cached_at")

                    if not cached_at:
                        try:
                            cached_at = datetime.fromtimestamp(
                                Path(path).stat().st_mtime,
                                timezone.utc,
                            ).isoformat()
                        except OSError:
                            cached_at = datetime.now(timezone.utc).isoformat()

                    history[title] = cached_at

            yield path, metadata

        self._save_history(history)

        if self._stopped():
            return

        available_slots = max(0, self.max_images - len(cached))

        print(f"[PICTURES] Cache ({self.theme}): {len(cached)}/{self.max_images} image(s)")

        search_state = self._search_is_due(len(cached))

        if search_state != "due":
            if search_state == "retry_pending":
                print(
                    f"[PICTURES] Search skipped: {self.theme} "
                    f"(retry pending)"
                )
            else:
                print(
                    f"[PICTURES] Search skipped: {self.theme} "
                    f"(cache up to date: {len(cached)}/{self.max_images})"
                )
            return

        yield from self._download_images(
            history,
            cached_titles,
            cached_paths,
            available_slots,
        )
