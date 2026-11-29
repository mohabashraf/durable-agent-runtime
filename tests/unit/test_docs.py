"""The submission docs meet the brief's constraints."""

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]


def test_design_doc_fits_two_pages_and_answers_the_brief():
    text = (ROOT / "docs" / "DESIGN.md").read_text()
    assert len(text.split()) <= 1300  # about two printed pages
    for topic in (
        "## 1. How a run's state is stored",
        "## 2. Guarantees",
        "## 3. A new message while the agent works",
        "## 4. Stopping the agent from doing what it shouldn't",
        "## 5. Scale",
        "## 6. What I chose not to do",
    ):
        assert topic in text, topic
    # The Postman demo is part of the submission.
    assert "Postman" in text and "Newman" in text


def test_readme_shows_how_to_run_try_watch_and_test():
    text = (ROOT / "README.md").read_text()
    for needle in (
        "docker compose up -d --build",
        "docker compose run --rm tests",
        "docker compose --profile postman run --rm newman",
        "docker-compose.chaos.yml",
        "http://localhost:3000",
        "docs/DESIGN.md",
    ):
        assert needle in text, needle
