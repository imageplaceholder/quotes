"""Comprehensive unit and integration tests for generator.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from unittest.mock import MagicMock

from PIL import Image
import pytest
import requests

WORKFLOWS_DIR = Path(__file__).resolve().parents[1]
if str(WORKFLOWS_DIR) not in sys.path:
    sys.path.insert(0, str(WORKFLOWS_DIR))

import generator  # noqa: E402


def _mock_response(
    status_code: int = 200,
    json_data: object = None,
    headers: dict[str, str] | None = None,
    json_error: bool = False,
) -> MagicMock:
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.headers = headers or {}
    if json_error:
        resp.json.side_effect = ValueError("invalid json")
    else:
        resp.json.return_value = json_data
    return resp


def test_tags_count_and_fallback_coverage():
    assert len(generator.TAGS) == 43
    assert len(set(generator.TAGS)) == 43
    bank = generator.load_fallback_quotes()
    for tag in generator.TAGS:
        assert tag in bank, f"Missing fallback quote for tag: {tag}"
        assert len(bank[tag]) >= 1
        for q in bank[tag]:
            assert q.content and q.author
            assert "could not load quote" not in q.content.lower()


def test_parse_quote_payload_variants():
    q1 = generator.parse_quote_payload(
        [{"content": "  Stay hungry.  ", "author": " Steve Jobs "}], "primary"
    )
    assert q1 == generator.Quote(
        content="Stay hungry.", author="Steve Jobs", source="primary"
    )

    q2 = generator.parse_quote_payload(
        {"quote": "Think different.", "author": "Someone"}, "secondary"
    )
    assert q2 == generator.Quote(
        content="Think different.", author="Someone", source="secondary"
    )

    assert generator.parse_quote_payload([], "primary") is None
    assert generator.parse_quote_payload({}, "primary") is None
    assert generator.parse_quote_payload({"content": "", "author": "A"}, "p") is None
    assert (
        generator.parse_quote_payload(
            {"content": "Could not load quote.", "author": "Unknown"}, "p"
        )
        is None
    )


def test_fetch_quote_retries_on_500_429_and_timeout():
    session = MagicMock(spec=requests.Session)
    sleeps: list[float] = []

    session.get.side_effect = [
        requests.Timeout("timed out"),
        _mock_response(status_code=429, headers={"Retry-After": "1"}),
        _mock_response(
            status_code=200,
            json_data=[{"content": "Persistence wins.", "author": "Tester"}],
        ),
    ]

    quote = generator.fetch_quote_from_url(
        "https://example.invalid/random",
        source="primary_tagged",
        session=session,
        max_attempts=3,
        base_delay=0.25,
        sleep_fn=sleeps.append,
    )
    assert quote == generator.Quote(
        content="Persistence wins.", author="Tester", source="primary_tagged"
    )
    assert sleeps == [0.25, 1.0]
    assert session.get.call_count == 3


def test_fetch_quote_retries_on_503_and_gives_up_cleanly():
    session = MagicMock(spec=requests.Session)
    sleeps: list[float] = []
    session.get.return_value = _mock_response(status_code=503)

    quote = generator.fetch_quote_from_url(
        "https://example.invalid/random",
        source="primary_tagged",
        session=session,
        max_attempts=3,
        base_delay=0.1,
        sleep_fn=sleeps.append,
    )
    assert quote is None
    assert sleeps == [0.1, 0.2]


def test_fetch_quote_handles_malformed_json():
    session = MagicMock(spec=requests.Session)
    session.get.return_value = _mock_response(status_code=200, json_error=True)

    quote = generator.fetch_quote_from_url(
        "https://example.invalid/random",
        source="primary_tagged",
        session=session,
        max_attempts=2,
        sleep_fn=lambda _: None,
    )
    assert quote is None


def test_fetch_quote_with_fallbacks_uses_secondary_api():
    session = MagicMock(spec=requests.Session)
    session.get.side_effect = [
        # Primary tagged fails (2 attempts)
        _mock_response(status_code=500),
        _mock_response(status_code=500),
        # Primary untagged fails (2 attempts)
        _mock_response(status_code=200, json_data=[]),
        _mock_response(status_code=200, json_data=[]),
        # Secondary API succeeds
        _mock_response(
            status_code=200,
            json_data={"quote": "Backup works.", "author": "Fallback Author"},
        ),
    ]

    quote = generator.fetch_quote_with_fallbacks(
        "business",
        session=session,
        max_attempts=2,
        sleep_fn=lambda _: None,
    )
    assert quote == generator.Quote(
        content="Backup works.", author="Fallback Author", source="secondary_api"
    )


def test_preserves_existing_valid_png_when_all_apis_fail(tmp_path: Path):
    bg = generator.load_background_image()
    existing_quote = generator.Quote(
        content="Original valid quote.", author="Original Author", source="primary_tagged"
    )
    existing_img = generator.render_quote_image(existing_quote, background=bg)
    target = tmp_path / "business.png"
    generator.atomic_save_png(existing_img, target)
    original_bytes = target.read_bytes()

    result = generator.generate_single_tag(
        "business",
        tmp_path,
        background=bg,
        fallback_bank=generator.load_fallback_quotes(),
        offline=False,
        fetch_fn=lambda _tag: None,
    )
    assert result.status == "preserved"
    assert target.read_bytes() == original_bytes


def test_uses_bundled_fallback_when_all_apis_fail_and_no_existing_png(tmp_path: Path):
    bg = generator.load_background_image()
    result = generator.generate_single_tag(
        "business",
        tmp_path,
        background=bg,
        fallback_bank=generator.load_fallback_quotes(),
        offline=False,
        fetch_fn=lambda _tag: None,
    )
    assert result.status == "bundled_fallback"
    ok, reason = generator.validate_png(tmp_path / "business.png")
    assert ok, reason


@pytest.mark.parametrize(
    "content,author",
    [
        ("Short quote.", "Author"),
        (
            "This is a very long quote designed to verify dynamic font scaling and word wrapping "
            * 6,
            "A Particularly Verbose Philosopher of Antiquity",
        ),
        (
            "<script>alert('xss')</script> & \"smart quotes\" — café naïve 日本語",
            "O'Brien & Co. <test>",
        ),
        (
            "Supercalifragilisticexpialidocious" * 3 + " wraps cleanly.",
            "LongWordTester",
        ),
    ],
)
def test_render_quote_image_edge_cases(tmp_path: Path, content: str, author: str):
    q = generator.Quote(content=content, author=author, source="test")
    img = generator.render_quote_image(q)
    assert img.size == (780, 740)
    out = tmp_path / "sample.png"
    generator.atomic_save_png(img, out)
    ok, reason = generator.validate_png(out)
    assert ok, reason


def test_render_with_missing_background_uses_gradient_fallback(tmp_path: Path):
    q = generator.Quote(content="Gradient fallback.", author="Tester", source="test")
    img = generator.render_quote_image(q, background_path=tmp_path / "nonexistent.jpg")
    assert img.size == (780, 740)
    out = tmp_path / "grad.png"
    generator.atomic_save_png(img, out)
    ok, reason = generator.validate_png(out)
    assert ok, reason


def test_validate_png_rejects_corrupt_wrong_size_and_blank(tmp_path: Path):
    corrupt = tmp_path / "corrupt.png"
    corrupt.write_bytes(b"not a png at all")
    ok, _ = generator.validate_png(corrupt)
    assert not ok

    wrong_size = tmp_path / "wrong.png"
    Image.new("RGB", (100, 100), (10, 20, 30)).save(wrong_size, format="PNG")
    ok, _ = generator.validate_png(wrong_size)
    assert not ok

    blank = tmp_path / "blank.png"
    Image.new("RGB", (780, 740), (0, 0, 0)).save(blank, format="PNG")
    ok, _ = generator.validate_png(blank)
    assert not ok


def test_cli_unknown_tag_exits_2(tmp_path: Path):
    rc = generator.main(["--output-dir", str(tmp_path), "--tags", "not-a-real-tag"])
    assert rc == 2


def test_cli_dry_run_leaves_target_untouched(tmp_path: Path):
    rc = generator.main(
        ["--output-dir", str(tmp_path), "--tags", "business,wisdom", "--offline", "--dry-run"]
    )
    assert rc == 0
    assert list(tmp_path.iterdir()) == []


def test_cli_offline_full_generation_and_validate_only(tmp_path: Path):
    rc = generator.main(["--output-dir", str(tmp_path), "--offline", "--workers", "4"])
    assert rc == 0

    for tag in generator.TAGS:
        assert (tmp_path / f"{tag}.png").is_file()

    data = json.loads((tmp_path / "data.json").read_text(encoding="utf-8"))
    assert set(data["quotes"].keys()) == set(generator.TAGS)
    assert data["quotes"]["business"] == "https://imageplaceholder.github.io/quotes/business.png"

    rc_val = generator.main(["--output-dir", str(tmp_path), "--validate-only"])
    assert rc_val == 0

    # Corrupt one PNG and verify --validate-only fails
    (tmp_path / "wisdom.png").write_bytes(b"broken")
    rc_bad = generator.main(["--output-dir", str(tmp_path), "--validate-only"])
    assert rc_bad == 1
