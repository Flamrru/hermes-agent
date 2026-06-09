import base64

import pytest


def _client():
    try:
        from starlette.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi/starlette not installed")

    from hermes_cli import web_server

    client = TestClient(web_server.app, base_url="http://127.0.0.1:9119")
    client.headers[web_server._SESSION_HEADER_NAME] = web_server._SESSION_TOKEN
    return client


@pytest.fixture
def workspace(tmp_path, monkeypatch, _isolate_hermes_home):
    from hermes_cli import web_server

    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setattr(
        web_server,
        "load_config",
        lambda: {"terminal": {"cwd": str(root)}},
    )
    return root


def test_file_preview_reads_configured_workspace_text(workspace):
    path = workspace / "note.md"
    path.write_text("# Hello\nremote desktop preview\n", encoding="utf-8")

    response = _client().get("/api/file-preview", params={"path": str(path)})

    assert response.status_code == 200
    body = response.json()
    assert body["path"] == str(path)
    assert body["language"] == "markdown"
    assert body["text"] == "# Hello\nremote desktop preview\n"
    assert body["truncated"] is False
    assert body["binary"] is False


def test_file_preview_rejects_paths_outside_workspace(workspace, tmp_path):
    path = tmp_path / "outside.txt"
    path.write_text("secret", encoding="utf-8")

    response = _client().get("/api/file-preview", params={"path": str(path)})

    assert response.status_code == 403


def test_media_endpoint_serves_workspace_images(workspace):
    path = workspace / "image.png"
    payload = b"\x89PNG\r\n\x1a\nfake"
    path.write_bytes(payload)

    response = _client().get("/api/media", params={"path": str(path)})

    assert response.status_code == 200
    expected = f"data:image/png;base64,{base64.b64encode(payload).decode('ascii')}"
    assert response.json()["data_url"] == expected
