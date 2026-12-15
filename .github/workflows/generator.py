#!/usr/bin/env python3
"""Bulletproof quote image generator for imageplaceholder/quotes.

Fetches quotes with retries and multi-source fallbacks, renders deterministic
780x740 PNG cards with Pillow (zero headless-browser dependency), writes files
atomically, validates every output, and never overwrites a valid PNG with an
error placeholder.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import random
import re
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Sequence

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageStat
import requests

IMAGE_WIDTH = 780
IMAGE_HEIGHT = 740
IMAGE_SIZE = (IMAGE_WIDTH, IMAGE_HEIGHT)

BASE_PUBLIC_URL = "https://imageplaceholder.github.io/quotes"
PRIMARY_TAGGED_API = "https://johndturn-quotableapiproxy.web.val.run/random?tags={tag}"
PRIMARY_UNTAGGED_API = "https://johndturn-quotableapiproxy.web.val.run/random"
SECONDARY_API = "https://dummyjson.com/quotes/random"

WORKFLOW_DIR = Path(__file__).resolve().parent
ASSETS_DIR = WORKFLOW_DIR / "assets"
DEFAULT_BACKGROUND_PATH = ASSETS_DIR / "background.jpg"
DEFAULT_FALLBACK_QUOTES_PATH = ASSETS_DIR / "fallback_quotes.json"

TAGS: tuple[str, ...] = (
    "business",
    "change",
    "character",
    "competition",
    "conservative",
    "courage",
    "education",
    "faith",
    "family",
    "famous-quotes",
    "film",
    "freedom",
    "friendship",
    "future",
    "happiness",
    "history",
    "honor",
    "humorous",
    "inspirational",
    "leadership",
    "life",
    "literature",
    "love",
    "motivational",
    "nature",
    "pain",
    "philosophy",
    "politics",
    "power-quotes",
    "religion",
    "science",
    "self",
    "self-help",
    "social-justice",
    "spirituality",
    "sports",
    "success",
    "technology",
    "time",
    "truth",
    "virtue",
    "war",
    "wisdom",
)

FONT_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeMono.ttf",
    "/usr/share/fonts/TTF/DejaVuSansMono.ttf",
    "/System/Library/Fonts/Menlo.ttc",
    "/System/Library/Fonts/Courier.dfont",
    "C:/Windows/Fonts/cour.ttf",
    "C:/Windows/Fonts/consola.ttf",
)

RETRYABLE_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})
TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

_THREAD_LOCAL = threading.local()


@dataclass(frozen=True)
class Quote:
    content: str
    author: str
    source: str


@dataclass(frozen=True)
class TagResult:
    tag: str
    status: str  # fetched | fallback_api | bundled_fallback | preserved | failed
    source: str
    error: str | None = None


def _get_session() -> requests.Session:
    session = getattr(_THREAD_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": "imageplaceholder-quotes-generator/2.0 (+https://github.com/imageplaceholder/quotes)",
                "Accept": "application/json",
            }
        )
        _THREAD_LOCAL.session = session
    return session


def _normalize_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split()).strip()


def parse_quote_payload(payload: Any, source: str) -> Quote | None:
    """Extract and validate a Quote from Quotable or DummyJSON payloads."""
    item: Any = payload
    if isinstance(payload, list):
        if not payload:
            return None
        item = payload[0]
    if not isinstance(item, Mapping):
        return None

    content = _normalize_text(item.get("content") or item.get("quote"))
    author = _normalize_text(item.get("author"))

    if not content or not author:
        return None
    if len(content) > 1000 or len(author) > 150:
        return None
    if "could not load quote" in content.lower():
        return None

    return Quote(content=content, author=author, source=source)


def _retry_after_seconds(response: requests.Response, default_delay: float) -> float:
    header = response.headers.get("Retry-After")
    if header:
        try:
            parsed = float(header.strip())
            if parsed >= 0:
                return min(parsed, 10.0)
        except ValueError:
            pass
    return default_delay


def fetch_quote_from_url(
    url: str,
    source: str,
    *,
    session: requests.Session | None = None,
    timeout: tuple[float, float] = (5.0, 10.0),
    max_attempts: int = 3,
    base_delay: float = 0.5,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Quote | None:
    """Fetch and validate a quote from one endpoint with exponential backoff."""
    sess = session or _get_session()
    for attempt in range(1, max_attempts + 1):
        try:
            response = sess.get(url, timeout=timeout)
        except requests.RequestException:
            if attempt < max_attempts:
                sleep_fn(base_delay * (2 ** (attempt - 1)))
            continue

        if response.status_code == 200:
            try:
                payload = response.json()
            except ValueError:
                return None
            quote = parse_quote_payload(payload, source=source)
            if quote is not None:
                return quote
            # Malformed/empty 200 payload: retry once in case of transient proxy glitch
            if attempt < max_attempts:
                sleep_fn(base_delay * (2 ** (attempt - 1)))
            continue

        if response.status_code in RETRYABLE_STATUS_CODES and attempt < max_attempts:
            delay = _retry_after_seconds(response, base_delay * (2 ** (attempt - 1)))
            sleep_fn(delay)
            continue

        return None

    return None


def load_fallback_quotes(
    path: Path = DEFAULT_FALLBACK_QUOTES_PATH,
) -> dict[str, list[Quote]]:
    """Load bundled curated quotes per tag."""
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    bank: dict[str, list[Quote]] = {}
    if not isinstance(raw, Mapping):
        return bank
    for tag, entries in raw.items():
        quotes: list[Quote] = []
        if isinstance(entries, list):
            for entry in entries:
                q = parse_quote_payload(entry, source="bundled_fallback")
                if q is not None:
                    quotes.append(q)
        if quotes:
            bank[str(tag)] = quotes
    return bank


def pick_bundled_quote(
    tag: str,
    fallback_bank: Mapping[str, Sequence[Quote]],
    rng: random.Random | None = None,
) -> Quote:
    """Select a real quote from the bundled bank for `tag` (or any tag if missing)."""
    chooser = rng or random
    candidates = fallback_bank.get(tag)
    if candidates:
        return chooser.choice(list(candidates))
    for entries in fallback_bank.values():
        if entries:
            return chooser.choice(list(entries))
    return Quote(
        content="Simplicity is prerequisite for reliability.",
        author="Edsger W. Dijkstra",
        source="bundled_fallback",
    )


def fetch_quote_with_fallbacks(
    tag: str,
    *,
    session: requests.Session | None = None,
    timeout: tuple[float, float] = (5.0, 10.0),
    max_attempts: int = 3,
    base_delay: float = 0.5,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Quote | None:
    """Try primary tagged API, then untagged primary, then secondary public API."""
    endpoints = (
        (PRIMARY_TAGGED_API.format(tag=tag), "primary_tagged"),
        (PRIMARY_UNTAGGED_API, "primary_untagged"),
        (SECONDARY_API, "secondary_api"),
    )
    for url, source in endpoints:
        quote = fetch_quote_from_url(
            url,
            source=source,
            session=session,
            timeout=timeout,
            max_attempts=max_attempts,
            base_delay=base_delay,
            sleep_fn=sleep_fn,
        )
        if quote is not None:
            return quote
    return None


def _build_gradient_background(size: tuple[int, int] = IMAGE_SIZE) -> Image.Image:
    """Fallback scenic mountain-lake twilight gradient if background.jpg is absent."""
    width, height = size
    img = Image.new("RGB", (width, height))
    pixels = img.load()
    for y in range(height):
        t = y / max(height - 1, 1)
        if t < 0.55:
            # Twilight alpine sky
            u = t / 0.55
            r = int(28 + 38 * u)
            g = int(42 + 54 * u)
            b = int(68 + 62 * u)
        else:
            # Deep glacial lake reflection
            u = (t - 0.55) / 0.45
            r = int(16 + 18 * (1 - u))
            g = int(46 + 44 * (1 - u))
            b = int(62 + 52 * (1 - u))
        for x in range(width):
            pixels[x, y] = (r, g, b)
    return img


def load_background_image(
    background_path: Path | None = DEFAULT_BACKGROUND_PATH,
) -> Image.Image:
    """Load and fit the 780x740 background image, falling back to a gradient."""
    if background_path is not None and background_path.is_file():
        try:
            with Image.open(background_path) as raw:
                rgb = raw.convert("RGB")
                if rgb.size == IMAGE_SIZE:
                    return rgb.copy()
                # Cover-fit without distorting aspect ratio
                src_w, src_h = rgb.size
                scale = max(IMAGE_WIDTH / src_w, IMAGE_HEIGHT / src_h)
                new_w = max(IMAGE_WIDTH, int(round(src_w * scale)))
                new_h = max(IMAGE_HEIGHT, int(round(src_h * scale)))
                resized = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)
                left = (new_w - IMAGE_WIDTH) // 2
                top = (new_h - IMAGE_HEIGHT) // 2
                return resized.crop((left, top, left + IMAGE_WIDTH, top + IMAGE_HEIGHT))
        except OSError:
            pass
    return _build_gradient_background(IMAGE_SIZE)


def _find_font_path(font_path: Path | None = None) -> str | None:
    if font_path is not None and font_path.is_file():
        return str(font_path)
    for candidate in FONT_CANDIDATES:
        if os.path.isfile(candidate):
            return candidate
    return None


def _load_font(
    size: int, font_path: str | None
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if font_path:
        try:
            return ImageFont.truetype(font_path, size=size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _text_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
) -> int:
    if not text:
        return 0
    bbox = draw.textbbox((0, 0), text, font=font)
    return max(0, int(bbox[2] - bbox[0]))


def _line_height(
    draw: ImageDraw.ImageDraw,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
) -> int:
    bbox = draw.textbbox((0, 0), "AgypQ|-", font=font)
    return max(12, int(bbox[3] - bbox[1]))


def _break_long_word(
    draw: ImageDraw.ImageDraw,
    word: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> list[str]:
    parts: list[str] = []
    current = ""
    for ch in word:
        candidate = current + ch
        if current and _text_width(draw, candidate, font) > max_width:
            parts.append(current)
            current = ch
        else:
            current = candidate
    if current:
        parts.append(current)
    return parts


def wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> list[str]:
    """Word-wrap `text` so every line fits strictly within `max_width` pixels."""
    words = text.split()
    if not words:
        return [""]

    lines: list[str] = []
    current = ""
    for word in words:
        if _text_width(draw, word, font) > max_width:
            if current:
                lines.append(current)
                current = ""
            chunks = _break_long_word(draw, word, font, max_width)
            lines.extend(chunks[:-1])
            current = chunks[-1]
            continue

        candidate = f"{current} {word}" if current else word
        if not current or _text_width(draw, candidate, font) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word

    if current:
        lines.append(current)
    return lines


def render_quote_image(
    quote: Quote,
    *,
    background: Image.Image | None = None,
    background_path: Path | None = DEFAULT_BACKGROUND_PATH,
    font_path: Path | None = None,
) -> Image.Image:
    """Render a 780x740 quote card matching the established visual style."""
    bg = (
        background.copy()
        if background is not None
        else load_background_image(background_path)
    )
    if bg.size != IMAGE_SIZE:
        bg = bg.resize(IMAGE_SIZE, Image.Resampling.LANCZOS)
    canvas = bg.convert("RGBA")

    card_width = 684
    card_left = (IMAGE_WIDTH - card_width) // 2
    card_top = 60
    min_card_height = 460
    max_card_height = IMAGE_HEIGHT - card_top - 60  # 620 px max so bottom margin >= 60

    pad_x = 34
    pad_y = 32
    max_text_width = card_width - 2 * pad_x
    max_text_height = max_card_height - 2 * pad_y

    resolved_font = _find_font_path(font_path)
    probe_draw = ImageDraw.Draw(canvas)

    author_text = f"-{quote.author}"
    chosen: tuple[
        ImageFont.FreeTypeFont | ImageFont.ImageFont,
        ImageFont.FreeTypeFont | ImageFont.ImageFont,
        list[str],
        list[str],
        int,
        int,
        int,
        int,
    ] | None = None

    for quote_size in range(38, 13, -2):
        author_size = min(46, max(16, int(round(quote_size * 1.18))))
        q_font = _load_font(quote_size, resolved_font)
        a_font = _load_font(author_size, resolved_font)

        q_lines = wrap_text(probe_draw, quote.content, q_font, max_text_width)
        a_lines = wrap_text(probe_draw, author_text, a_font, max_text_width)

        q_lh = _line_height(probe_draw, q_font)
        a_lh = _line_height(probe_draw, a_font)
        q_step = int(round(q_lh * 1.28))
        a_step = int(round(a_lh * 1.22))
        section_gap = max(18, int(round(q_lh * 0.75)))

        total_height = (
            len(q_lines) * q_step
            + section_gap
            + len(a_lines) * a_step
        )
        if total_height <= max_text_height:
            chosen = (q_font, a_font, q_lines, a_lines, q_step, a_step, section_gap, total_height)
            break

    if chosen is None:
        # Extreme fallback for unusually long input: smallest readable font + ellipsis
        q_font = _load_font(14, resolved_font)
        a_font = _load_font(16, resolved_font)
        q_lines = wrap_text(probe_draw, quote.content, q_font, max_text_width)
        a_lines = wrap_text(probe_draw, author_text, a_font, max_text_width)[:2]
        q_lh = _line_height(probe_draw, q_font)
        a_lh = _line_height(probe_draw, a_font)
        q_step = int(round(q_lh * 1.22))
        a_step = int(round(a_lh * 1.2))
        section_gap = 14
        max_q_lines = max(1, (max_text_height - section_gap - len(a_lines) * a_step) // q_step)
        if len(q_lines) > max_q_lines:
            q_lines = q_lines[:max_q_lines]
            q_lines[-1] = q_lines[-1].rstrip(" .")[: max(1, len(q_lines[-1]) - 3)] + "..."
        total_height = len(q_lines) * q_step + section_gap + len(a_lines) * a_step
        chosen = (q_font, a_font, q_lines, a_lines, q_step, a_step, section_gap, total_height)

    q_font, a_font, q_lines, a_lines, q_step, a_step, section_gap, total_height = chosen
    card_height = min(max_card_height, max(min_card_height, total_height + 2 * pad_y))
    card_box = (card_left, card_top, card_left + card_width, card_top + card_height)

    # Drop shadow layer
    shadow = Image.new("RGBA", IMAGE_SIZE, (0, 0, 0, 0))
    shadow_draw = ImageDraw.Draw(shadow)
    shadow_draw.rounded_rectangle(
        (card_box[0], card_box[1] + 4, card_box[2], card_box[3] + 4),
        radius=5,
        fill=(0, 0, 0, 210),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=12))
    canvas = Image.alpha_composite(canvas, shadow)

    # Black card with crisp 3px white border
    card_layer = Image.new("RGBA", IMAGE_SIZE, (0, 0, 0, 0))
    card_draw = ImageDraw.Draw(card_layer)
    card_draw.rounded_rectangle(
        card_box,
        radius=5,
        fill=(0, 0, 0, 255),
        outline=(255, 255, 255, 255),
        width=3,
    )
    canvas = Image.alpha_composite(canvas, card_layer)

    # Draw quote text and author inside the card
    draw = ImageDraw.Draw(canvas)
    y = card_top + pad_y
    text_x = card_left + pad_x
    for line in q_lines:
        draw.text((text_x, y), line, fill=(255, 255, 255, 255), font=q_font)
        y += q_step

    y += section_gap
    for line in a_lines:
        draw.text((text_x, y), line, fill=(255, 255, 255, 255), font=a_font)
        y += a_step

    return canvas.convert("RGB")


def validate_png(path: Path) -> tuple[bool, str]:
    """Verify a PNG exists, is valid PNG, exact 780x740, and non-blank."""
    if not path.is_file():
        return False, f"missing file: {path}"
    if path.stat().st_size == 0:
        return False, f"empty file: {path}"
    try:
        with Image.open(path) as img:
            if img.format != "PNG":
                return False, f"not a PNG ({img.format}): {path}"
            if img.size != IMAGE_SIZE:
                return False, f"wrong dimensions {img.size} != {IMAGE_SIZE}: {path}"
            rgb = img.convert("RGB")
            stat = ImageStat.Stat(rgb)
            if max(stat.stddev) < 5.0:
                return False, f"image appears blank/uniform (stddev={stat.stddev}): {path}"
    except Exception as exc:  # noqa: BLE001
        return False, f"corrupt PNG ({exc}): {path}"
    return True, "ok"


def atomic_save_png(img: Image.Image, target_path: Path) -> None:
    """Write PNG to a temp file in the same directory, validate, then atomically replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        img.save(tmp_path, format="PNG", optimize=True)
        os.chmod(tmp_path, 0o644)
        ok, reason = validate_png(tmp_path)
        if not ok:
            raise ValueError(f"Generated PNG failed validation: {reason}")
        os.replace(tmp_path, target_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def build_data_json_payload(
    tags: Sequence[str] = TAGS,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    timestamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M:%S")
    return {
        "lastUpdated": timestamp,
        "quotes": {tag: f"{BASE_PUBLIC_URL}/{tag}.png" for tag in tags},
    }


def validate_data_json(
    path: Path, expected_tags: Sequence[str] = TAGS
) -> tuple[bool, str]:
    """Validate data.json exists and matches the exact public schema."""
    if not path.is_file():
        return False, f"missing data.json: {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, f"invalid JSON in {path}: {exc}"

    if not isinstance(data, Mapping):
        return False, "data.json root must be an object"

    last_updated = data.get("lastUpdated")
    if not isinstance(last_updated, str) or not TIMESTAMP_RE.match(last_updated):
        return False, f"invalid lastUpdated timestamp: {last_updated!r}"

    quotes_map = data.get("quotes")
    if not isinstance(quotes_map, Mapping):
        return False, "data.json 'quotes' field must be an object"

    missing = [t for t in expected_tags if t not in quotes_map]
    if missing:
        return False, f"data.json missing tags: {missing[:5]}"

    for tag in expected_tags:
        expected_url = f"{BASE_PUBLIC_URL}/{tag}.png"
        if quotes_map.get(tag) != expected_url:
            return False, f"wrong URL for {tag}: {quotes_map.get(tag)!r}"

    return True, "ok"


def atomic_save_data_json(
    output_dir: Path,
    tags: Sequence[str] = TAGS,
    *,
    now: datetime | None = None,
) -> Path:
    """Atomically write and validate data.json."""
    target_path = output_dir / "data.json"
    payload = build_data_json_payload(tags, now=now)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".data.json.",
        suffix=".tmp",
        dir=str(output_dir),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=4) + "\n",
            encoding="utf-8",
        )
        os.chmod(tmp_path, 0o644)
        ok, reason = validate_data_json(tmp_path, expected_tags=tags)
        if not ok:
            raise ValueError(f"Generated data.json failed validation: {reason}")
        os.replace(tmp_path, target_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return target_path


def validate_output_dir(
    output_dir: Path,
    tags: Sequence[str] = TAGS,
    *,
    check_data_json: bool = True,
) -> list[str]:
    """Validate all expected PNGs and data.json in `output_dir`, returning error strings."""
    errors: list[str] = []
    for tag in tags:
        ok, reason = validate_png(output_dir / f"{tag}.png")
        if not ok:
            errors.append(f"{tag}: {reason}")
    if check_data_json:
        ok, reason = validate_data_json(output_dir / "data.json", expected_tags=TAGS)
        if not ok:
            errors.append(f"data.json: {reason}")
    return errors


def generate_single_tag(
    tag: str,
    output_dir: Path,
    *,
    background: Image.Image,
    fallback_bank: Mapping[str, Sequence[Quote]],
    offline: bool = False,
    font_path: Path | None = None,
    fetch_fn: Callable[[str], Quote | None] | None = None,
) -> TagResult:
    """Generate (or preserve on total live-API failure) one tag's PNG."""
    target_path = output_dir / f"{tag}.png"
    quote: Quote | None = None
    status = "fetched"

    if offline:
        quote = pick_bundled_quote(tag, fallback_bank)
        status = "bundled_fallback"
    else:
        fetcher = fetch_fn or fetch_quote_with_fallbacks
        quote = fetcher(tag)
        if quote is not None:
            status = "fetched" if quote.source == "primary_tagged" else "fallback_api"
        else:
            existing_ok, _ = validate_png(target_path)
            if existing_ok:
                return TagResult(tag=tag, status="preserved", source="existing_png")
            quote = pick_bundled_quote(tag, fallback_bank)
            status = "bundled_fallback"

    try:
        img = render_quote_image(quote, background=background, font_path=font_path)
        atomic_save_png(img, target_path)
        return TagResult(tag=tag, status=status, source=quote.source)
    except Exception as exc:  # noqa: BLE001
        return TagResult(tag=tag, status="failed", source=quote.source, error=str(exc))


def parse_tags_arg(raw: str | None) -> list[str]:
    if not raw or not raw.strip():
        return list(TAGS)
    requested = [item.strip() for item in raw.split(",") if item.strip()]
    unknown = [t for t in requested if t not in TAGS]
    if unknown:
        raise ValueError(
            f"Unknown tag(s): {', '.join(unknown)}. Valid tags: {', '.join(TAGS)}"
        )
    # Deduplicate while preserving order
    return list(dict.fromkeys(requested))


def run_generation(
    *,
    output_dir: Path,
    selected_tags: Sequence[str],
    offline: bool = False,
    workers: int = 4,
    background_path: Path = DEFAULT_BACKGROUND_PATH,
    fallback_quotes_path: Path = DEFAULT_FALLBACK_QUOTES_PATH,
    font_path: Path | None = None,
    fetch_fn: Callable[[str], Quote | None] | None = None,
    write_data_json: bool = True,
) -> list[TagResult]:
    output_dir.mkdir(parents=True, exist_ok=True)
    background = load_background_image(background_path)
    fallback_bank = load_fallback_quotes(fallback_quotes_path)

    max_workers = max(1, min(int(workers), 8, len(selected_tags) or 1))
    results: list[TagResult] = []
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(
                generate_single_tag,
                tag,
                output_dir,
                background=background,
                fallback_bank=fallback_bank,
                offline=offline,
                font_path=font_path,
                fetch_fn=fetch_fn,
            ): tag
            for tag in selected_tags
        }
        for future in as_completed(futures):
            results.append(future.result())

    results.sort(key=lambda r: r.tag)
    if write_data_json:
        atomic_save_data_json(output_dir, tags=TAGS)
    return results


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate bulletproof 780x740 quote PNG images and data.json."
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("."),
        help="Directory where <tag>.png and data.json are written (default: .).",
    )
    parser.add_argument(
        "--tags",
        type=str,
        default="",
        help="Optional comma-separated subset of tags to generate (default: all 43 tags).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Render and validate into a temporary directory without modifying --output-dir.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Use bundled fallback quotes only (no network requests).",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate existing <tag>.png files and data.json in --output-dir without regenerating.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Number of concurrent worker threads (default: 4, max: 8).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        selected_tags = parse_tags_arg(args.tags)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.validate_only:
        errors = validate_output_dir(args.output_dir, tags=selected_tags)
        if errors:
            for err in errors:
                print(f"Validation error: {err}", file=sys.stderr)
            return 1
        print(
            f"Validation passed: {len(selected_tags)} PNG(s) and data.json are valid in {args.output_dir}"
        )
        return 0

    def _execute(target_dir: Path) -> int:
        results = run_generation(
            output_dir=target_dir,
            selected_tags=selected_tags,
            offline=args.offline,
            workers=args.workers,
            write_data_json=True,
        )
        counts: dict[str, int] = {
            "fetched": 0,
            "fallback_api": 0,
            "bundled_fallback": 0,
            "preserved": 0,
            "failed": 0,
        }
        for res in results:
            counts[res.status] = counts.get(res.status, 0) + 1
            if res.status == "failed":
                print(f"FAILED {res.tag}: {res.error}", file=sys.stderr)
            elif res.status == "preserved":
                print(
                    f"WARN {res.tag}: live APIs unavailable; preserved existing valid PNG",
                    file=sys.stderr,
                )

        print(
            "Summary: "
            + ", ".join(f"{k}={v}" for k, v in counts.items())
            + f" (total={len(results)})"
        )

        if counts["failed"] > 0:
            return 1

        # Validate every generated tag PNG and data.json
        errors = validate_output_dir(
            target_dir,
            tags=selected_tags,
            check_data_json=True,
        )
        if errors:
            for err in errors:
                print(f"Post-generation validation error: {err}", file=sys.stderr)
            return 1

        return 0

    if args.dry_run:
        with tempfile.TemporaryDirectory(prefix="quotes-dry-run-") as tmpdir:
            print(f"Dry run: generating into temporary directory {tmpdir}")
            rc = _execute(Path(tmpdir))
            if rc == 0:
                print("Dry run succeeded; target output directory was not modified.")
            return rc

    return _execute(args.output_dir)


if __name__ == "__main__":
    raise SystemExit(main())
