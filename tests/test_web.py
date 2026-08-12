"""Deployment smoke tests for the map application.

The frontend logic itself is not covered here - there is no JS test runner in
this project. What these do cover is the wiring that is easy to break in a
config change and silent when it breaks: nginx serving the assets, and the
reverse proxy stripping the /api prefix so the page's fetches reach the API.
"""

import json
import os
import urllib.error
import urllib.request

import pytest

WEB_URL = os.environ.get("OGN_WEB_URL", "http://127.0.0.1:8080")


def get(path: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(f"{WEB_URL}{path}", timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        pytest.skip(f"web container not running at {WEB_URL}: {e}")


@pytest.mark.parametrize("path", ["/", "/style.css", "/app.js"])
def test_static_assets_are_served(path):
    status, body = get(path)
    assert status == 200
    assert body


def test_index_references_its_assets():
    """A renamed asset that nothing loads produces a blank page, not an error."""
    _, body = get("/")
    page = body.decode()
    assert "app.js" in page
    assert "style.css" in page
    assert "maplibre" in page


@pytest.mark.parametrize("path", ["/health", "/live", "/receivers"])
def test_api_is_proxied_under_the_same_origin(path):
    """The page fetches /api/... so it needs no CORS and no API hostname baked in.

    The trailing slash on nginx's proxy_pass is what strips the prefix; without
    it every call 404s.
    """
    status, body = get(f"/api{path}")
    assert status == 200, f"/api{path} returned {status}"
    assert isinstance(json.loads(body), dict)


def test_proxied_health_reports_ingest_state():
    _, body = get("/api/health")
    payload = json.loads(body)
    assert payload["status"] == "ok"
    assert "ingest_stalled" in payload


def test_unknown_path_falls_back_to_the_app():
    """try_files sends unmatched paths to index.html rather than nginx's 404."""
    status, body = get("/some/deep/link")
    assert status == 200
    assert "app.js" in body.decode()
