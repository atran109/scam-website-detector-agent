"""Capture-only runs survive a browser crash (LOG 2026-11-16).

No real browser: Playwright, the browser launch and the per-site capture are replaced by fakes
that record which browser each site was loaded in."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scamhunter import pipeline
from scamhunter.models import Site, SiteStatus
from scamhunter.pipeline import (
    CAPTURE_GROUP_SIZE,
    Capture,
    capture_groups,
    capture_row_lost,
    merge_capture_rows,
    run_capture_only,
)

CLOSED = "TargetClosedError: Browser.new_context: Target page, context or browser has been closed"


def _sites(n: int) -> list[Site]:
    return [
        Site(
            site_id=f"{i:04d}",
            url=f"https://site{i}.example/",
            host=f"site{i}.example",
            registrable_domain=f"site{i}.example",
        )
        for i in range(1, n + 1)
    ]


def test_groups_are_at_most_the_group_size_and_keep_order() -> None:
    sites = _sites(120)
    groups = capture_groups(sites, 50)
    assert [len(g) for g in groups] == [50, 50, 20]
    assert [s for g in groups for s in g] == sites
    assert capture_groups([], 50) == []


def test_a_row_is_lost_when_the_browser_died_under_it() -> None:
    assert capture_row_lost({"site_id": "0001", "error": CLOSED})
    # A site that was mid-load when the browser died has no error, only notes.
    in_flight = {"site_id": "0002", "loaded": True, "notes": ["browser: Page.goto: " + CLOSED]}
    assert capture_row_lost(in_flight)
    assert not capture_row_lost({"site_id": "0003", "error": "site timeout"})
    assert not capture_row_lost({"site_id": "0004", "loaded": True, "notes": []})


def test_merge_keeps_rows_of_sites_this_run_did_not_touch() -> None:
    existing = [{"site_id": "0001", "loaded": True}, {"site_id": "0002", "error": CLOSED}]
    new = [{"site_id": "0002", "loaded": True}, {"site_id": "0003", "loaded": True}]
    assert merge_capture_rows(existing, new) == [
        {"site_id": "0001", "loaded": True},
        {"site_id": "0002", "loaded": True},
        {"site_id": "0003", "loaded": True},
    ]


class _FakeBrowser:
    def __init__(self, number: int) -> None:
        self.number = number
        self.dead = False
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class _FakePlaywright:
    async def __aenter__(self) -> "_FakePlaywright":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


def _run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sites: list[Site], crash_on: str | None
) -> tuple[list[dict], list[_FakeBrowser], dict[str, list[int]]]:
    """Run capture-only over fakes. `crash_on`: the site id whose first load kills its browser."""
    browsers: list[_FakeBrowser] = []
    loaded_in: dict[str, list[int]] = {}

    async def fake_launch(pw: object, proxy: str) -> _FakeBrowser:
        browsers.append(_FakeBrowser(len(browsers) + 1))
        return browsers[-1]

    async def fake_capture_site(ctx, site, triage, **kwargs) -> Capture:  # noqa: ANN001, ANN003
        browser = ctx.browser
        if site.site_id == crash_on and site.site_id not in loaded_in:
            browser.dead = True
        loaded_in.setdefault(site.site_id, []).append(browser.number)
        if browser.dead:
            raise RuntimeError(CLOSED)
        (ctx.site_dir(site) / "snapshots.jsonl").write_text("{}\n")
        return Capture(snapshots=[], notes=[], loaded=True)

    live = SimpleNamespace(status=SiteStatus.LIVE)
    monkeypatch.setattr(pipeline, "async_playwright", _FakePlaywright)
    monkeypatch.setattr(pipeline, "launch_browser", fake_launch)
    monkeypatch.setattr(pipeline, "capture_site", fake_capture_site)
    monkeypatch.setattr(pipeline, "require_egress_proxy", lambda: "http://proxy.example:3128")
    monkeypatch.setattr(pipeline, "load_triage", lambda path: {s.site_id: live for s in sites})
    settings = SimpleNamespace(
        run=SimpleNamespace(concurrency=1, site_timeout_s=5),
        llm=SimpleNamespace(gateway_url="http://gateway.example:8080"),
    )
    rows = asyncio.run(run_capture_only(settings, sites, tmp_path))  # type: ignore[arg-type]
    return rows, browsers, loaded_in


def test_each_group_gets_a_fresh_browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sites = _sites(CAPTURE_GROUP_SIZE + 5)
    rows, browsers, loaded_in = _run(tmp_path, monkeypatch, sites, crash_on=None)
    assert len(browsers) == 2
    assert all(b.closed for b in browsers)
    assert loaded_in["0001"] == [1]
    assert loaded_in[sites[-1].site_id] == [2]
    assert not any("error" in r for r in rows)


def test_sites_lost_to_a_crash_are_retried_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sites = _sites(6)
    rows, browsers, loaded_in = _run(tmp_path, monkeypatch, sites, crash_on="0003")
    # Sites 3 to 6 died with browser 1; each is retried in a browser of its own.
    assert len(browsers) == 5
    assert loaded_in["0002"] == [1]
    assert loaded_in["0003"] == [1, 2]
    assert loaded_in["0006"] == [1, 5]
    assert [r["site_id"] for r in rows] == [s.site_id for s in sites]
    assert not any("error" in r for r in rows)
    assert all(r.get("retried_after_browser_loss") for r in rows[2:])
    assert not any(r.get("retried_after_browser_loss") for r in rows[:2])


def test_rerun_keeps_earlier_rows_in_capture_jsonl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "capture.jsonl").write_text(json.dumps({"site_id": "0000", "loaded": True}) + "\n")
    _run(tmp_path, monkeypatch, _sites(2), crash_on=None)
    saved = [json.loads(x) for x in (tmp_path / "capture.jsonl").read_text().splitlines()]
    assert [r["site_id"] for r in saved] == ["0000", "0001", "0002"]
