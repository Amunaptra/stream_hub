from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from stream_hub_backend.api import create_app
from stream_hub_backend.settings import HubSettings


ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "secure-test-password"
ADMIN = {
    "Authorization": "Basic "
    + base64.b64encode(f"{ADMIN_USERNAME}:{ADMIN_PASSWORD}".encode()).decode()
}
DEVICE_TOKEN = "device-token-with-at-least-thirty-two-characters"


def payload(device_id: str = "odroid-test-001") -> dict:
    now = datetime.now(timezone.utc).isoformat()
    return {
        "device_id": device_id,
        "hostname": "stream-test-01",
        "agent_version": "0.1.0",
        "agent_port": 8787,
        "reported_config": {
            "revision": 4,
            "default_seconds": 20,
            "streams": [
                {
                    "id": "salon-1",
                    "enabled": True,
                    "seconds": 60,
                    "url": "http://media/salon-1.m3u8",
                }
            ],
        },
        "stream_health": [
            {
                "id": "salon-1",
                "url": "http://media/salon-1.m3u8",
                "enabled": True,
                "ok": True,
                "status_code": 200,
                "latency_ms": 37,
                "error": None,
                "checked_at": now,
            }
        ],
        "status": {
            "device_id": device_id,
            "hostname": "stream-test-01",
            "ip_addresses": ["192.168.1.31"],
            "player_service": "active",
            "player": {
                "status": "playing",
                "stream_id": "salon-1",
                "url": "http://media/salon-1.m3u8",
                "started_at": now,
                "updated_at": now,
            },
            "config_revision": 4,
            "cpu_percent": 12.0,
            "memory_percent": 30.0,
            "disk_percent": 25.0,
            "disk_free_bytes": 6_000_000_000,
            "log_usage_bytes": 100_000_000,
            "uptime_seconds": 7200,
            "temperature_c": 50.0,
            "timestamp": now,
        },
    }


def make_client(tmp_path):
    settings = HubSettings(
        database_file=tmp_path / "hub.sqlite3",
        admin_username=ADMIN_USERNAME,
        admin_password=ADMIN_PASSWORD,
        advertise_mdns=False,
    )
    app = create_app(settings)
    return TestClient(app), app


def test_unknown_device_is_auto_discovered_as_pending(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    with client:
        heartbeat = client.post(
            "/api/v1/devices/heartbeat",
            headers={"Authorization": f"Bearer {DEVICE_TOKEN}"},
            json=payload(),
        )
        unauthorized = client.get("/api/v1/devices")
        devices = client.get(
            "/api/v1/devices",
            headers=ADMIN,
        )

    assert heartbeat.status_code == 200
    assert heartbeat.json()["approved"] is False
    assert unauthorized.status_code == 401
    assert devices.status_code == 200
    assert devices.json()[0]["device_id"] == "odroid-test-001"
    assert devices.json()[0]["approved"] is False
    assert devices.json()[0]["online"] is True


def test_audio_config_round_trip(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    device = {"Authorization": f"Bearer {DEVICE_TOKEN}"}
    with client:
        client.post("/api/v1/devices/heartbeat", headers=device, json=payload())
        client.post("/api/v1/devices/odroid-test-001/approve", headers=ADMIN)
        result = client.put("/api/v1/devices/odroid-test-001/config", headers=ADMIN,
                            json={"streams": [], "audio": {"enabled": True, "volume": 24, "output": "usb"}})
        assert result.status_code == 200
        heartbeat = client.post("/api/v1/devices/heartbeat", headers=device, json=payload())
        assert heartbeat.json()["desired_config"]["audio"] == {"enabled": True, "volume": 24, "output": "usb"}
        saved = client.get("/api/v1/devices/odroid-test-001/config", headers=ADMIN)
        assert saved.json()["audio"] == result.json()["audio"]


def test_fallback_config_and_playing_source_round_trip(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    device = {"Authorization": f"Bearer {DEVICE_TOKEN}"}
    data = payload()
    data['agent_version'] = '0.1.11'
    data['status']['player']['source_role'] = 'fallback'
    data['status']['player']['url'] = 'rtmp://backup/live/one'
    with client:
        assert client.post('/api/v1/devices/heartbeat', headers=device, json=data).status_code == 200
        record = client.get('/api/v1/devices', headers=ADMIN).json()[0]
        assert record['current_source_role'] == 'fallback'
        assert record['current_stream_url'] == 'rtmp://backup/live/one'
        client.post('/api/v1/devices/odroid-test-001/approve', headers=ADMIN)
        draft = {'streams': [{'id': 'salon-1', 'url': 'rtmp://primary/live/one',
                              'fallback_enabled': True, 'fallback_url': 'rtmp://backup/live/one'}]}
        result = client.put('/api/v1/devices/odroid-test-001/config', headers=ADMIN, json=draft)
        assert result.status_code == 200
        desired = client.post('/api/v1/devices/heartbeat', headers=device, json=data).json()['desired_config']
        assert desired['streams'][0]['fallback_enabled']
        assert desired['streams'][0]['fallback_url'] == 'rtmp://backup/live/one'
        draft['streams'][0]['fallback_url'] = draft['streams'][0]['url']
        assert client.put('/api/v1/devices/odroid-test-001/config', headers=ADMIN, json=draft).status_code == 422


def test_fallback_cannot_silently_enable_on_legacy_agent(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    with client:
        client.post('/api/v1/devices/heartbeat', headers={'Authorization': f'Bearer {DEVICE_TOKEN}'}, json=payload())
        client.post('/api/v1/devices/odroid-test-001/approve', headers=ADMIN)
        result = client.put('/api/v1/devices/odroid-test-001/config', headers=ADMIN, json={
            'streams': [{'id': 'one', 'url': 'rtmp://primary/live', 'fallback_enabled': True,
                         'fallback_url': 'rtmp://backup/live'}]})
        assert result.status_code == 409


def test_device_can_be_approved_and_next_heartbeat_reports_approval(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    admin = ADMIN
    device = {"Authorization": f"Bearer {DEVICE_TOKEN}"}
    with client:
        client.post("/api/v1/devices/heartbeat", headers=device, json=payload())
        approved = client.post("/api/v1/devices/odroid-test-001/approve", headers=admin)
        heartbeat = client.post(
            "/api/v1/devices/heartbeat", headers=device, json=payload()
        )

    assert approved.status_code == 200
    assert heartbeat.json()["approved"] is True


def test_admin_can_name_device_and_heartbeat_preserves_name(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    device = {"Authorization": f"Bearer {DEVICE_TOKEN}"}
    with client:
        client.post("/api/v1/devices/heartbeat", headers=device, json=payload())
        renamed = client.put(
            "/api/v1/devices/odroid-test-001/name",
            headers=ADMIN,
            json={"display_name": "  Salon Ekranı  "},
        )
        client.post("/api/v1/devices/heartbeat", headers=device, json=payload())
        persisted = client.get("/api/v1/devices/odroid-test-001", headers=ADMIN)
        cleared = client.put(
            "/api/v1/devices/odroid-test-001/name",
            headers=ADMIN,
            json={"display_name": ""},
        )

    assert renamed.status_code == 200
    assert renamed.json()["display_name"] == "Salon Ekranı"
    assert persisted.json()["display_name"] == "Salon Ekranı"
    assert persisted.json()["hostname"] == "stream-test-01"
    assert cleared.json()["display_name"] is None


def test_registered_device_rejects_a_different_token(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    with client:
        first = client.post(
            "/api/v1/devices/heartbeat",
            headers={"Authorization": f"Bearer {DEVICE_TOKEN}"},
            json=payload(),
        )
        rejected = client.post(
            "/api/v1/devices/heartbeat",
            headers={"Authorization": "Bearer a-different-device-token-that-is-long-enough"},
            json=payload(),
        )

    assert first.status_code == 200
    assert rejected.status_code == 401


def test_heartbeat_rejects_mismatched_device_identity(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    broken = payload()
    broken["status"]["device_id"] = "another-device"
    with client:
        response = client.post(
            "/api/v1/devices/heartbeat",
            headers={"Authorization": f"Bearer {DEVICE_TOKEN}"},
            json=broken,
        )

    assert response.status_code == 400


def test_missing_device_returns_not_found(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    with client:
        response = client.get(
            "/api/v1/devices/missing",
            headers=ADMIN,
        )
    assert response.status_code == 404


def test_browser_session_uses_http_only_cookie(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    with client:
        denied = client.get("/api/v1/devices")
        bad_login = client.post(
            "/api/v1/session",
            json={"username": ADMIN_USERNAME, "password": "wrong-password"},
        )
        login = client.post(
            "/api/v1/session",
            json={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
        )
        allowed = client.get("/api/v1/devices")
        logout = client.delete("/api/v1/session")
        denied_again = client.get("/api/v1/devices")

    assert denied.status_code == 401
    assert "www-authenticate" not in denied.headers
    assert bad_login.status_code == 401
    assert login.status_code == 200
    assert "HttpOnly" in login.headers["set-cookie"]
    assert "SameSite=strict" in login.headers["set-cookie"]
    assert allowed.status_code == 200
    assert logout.status_code == 200
    assert denied_again.status_code == 401


def test_admin_can_change_username_and_password(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    with client:
        client.post(
            "/api/v1/session",
            json={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
        )
        profile = client.get("/api/v1/admin/profile")
        wrong = client.put(
            "/api/v1/admin/credentials",
            json={
                "current_password": "incorrect-password",
                "username": "operator",
                "new_password": "new-secure-password",
            },
        )
        changed = client.put(
            "/api/v1/admin/credentials",
            json={
                "current_password": ADMIN_PASSWORD,
                "username": "operator",
                "new_password": "new-secure-password",
            },
        )
        old_login = client.post(
            "/api/v1/session",
            json={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
        )
        new_login = client.post(
            "/api/v1/session",
            json={"username": "operator", "password": "new-secure-password"},
        )

    assert profile.json() == {"username": ADMIN_USERNAME}
    assert wrong.status_code == 403
    assert changed.status_code == 200
    assert old_login.status_code == 401
    assert new_login.status_code == 200


def test_hub_serves_local_dashboard(tmp_path) -> None:
    settings = HubSettings(
        database_file=tmp_path / "hub.sqlite3",
        admin_username=ADMIN_USERNAME,
        admin_password=ADMIN_PASSWORD,
        advertise_mdns=False,
        ui_dir=Path(__file__).resolve().parents[1] / "hub" / "ui",
    )
    client = TestClient(create_app(settings))
    with client:
        root = client.get("/", follow_redirects=False)
        page = client.get("/ui/")

    assert root.status_code == 307
    assert root.headers["location"] == "/ui/"
    assert page.status_code == 200
    assert "Stream Hub" in page.text


def test_device_becomes_offline_after_heartbeat_deadline(tmp_path) -> None:
    client, app = make_client(tmp_path)
    admin = ADMIN
    device = {"Authorization": f"Bearer {DEVICE_TOKEN}"}
    with client:
        client.post("/api/v1/devices/heartbeat", headers=device, json=payload())
        old = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
        with app.state.database.connect() as connection:
            connection.execute(
                "UPDATE devices SET last_seen = ? WHERE device_id = ?",
                (old, "odroid-test-001"),
            )
        response = client.get("/api/v1/devices", headers=admin)

    assert response.status_code == 200
    assert response.json()[0]["online"] is False


def test_approved_device_receives_config_and_reports_completion(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    admin = ADMIN
    device = {"Authorization": f"Bearer {DEVICE_TOKEN}"}
    with client:
        client.post("/api/v1/devices/heartbeat", headers=device, json=payload())
        denied = client.put(
            "/api/v1/devices/odroid-test-001/config",
            headers=admin,
            json={"default_seconds": 20, "streams": []},
        )
        client.post("/api/v1/devices/odroid-test-001/approve", headers=admin)
        desired = client.put(
            "/api/v1/devices/odroid-test-001/config",
            headers=admin,
            json={
                "default_seconds": 20,
                "streams": [
                    {
                        "id": "new-stream",
                        "enabled": True,
                        "seconds": 30,
                        "url": "http://media/new.m3u8",
                    }
                ],
            },
        )
        heartbeat = client.post(
            "/api/v1/devices/heartbeat", headers=device, json=payload()
        )
        result = client.post(
            "/api/v1/devices/odroid-test-001/config-result",
            headers=device,
            json={"revision": desired.json()["revision"], "ok": True, "message": "applied"},
        )
        inventory = client.get("/api/v1/devices", headers=admin)

    assert denied.status_code == 403
    assert desired.status_code == 200
    assert desired.json()["revision"] == 5
    assert heartbeat.json()["desired_config"]["revision"] == 5
    assert result.status_code == 204
    assert inventory.json()[0]["desired_revision"] == 5
    assert inventory.json()[0]["config_sync_status"] == "applied"


def test_hub_reads_reported_config_before_any_desired_config_exists(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    admin = ADMIN
    device = {"Authorization": f"Bearer {DEVICE_TOKEN}"}
    with client:
        client.post("/api/v1/devices/heartbeat", headers=device, json=payload())
        response = client.get(
            "/api/v1/devices/odroid-test-001/config", headers=admin
        )

    assert response.status_code == 200
    assert response.json()["revision"] == 4
    assert response.json()["streams"][0]["id"] == "salon-1"


def test_hub_stores_and_returns_stream_health(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    admin = ADMIN
    device = {"Authorization": f"Bearer {DEVICE_TOKEN}"}
    with client:
        client.post("/api/v1/devices/heartbeat", headers=device, json=payload())
        unauthorized = client.get(
            "/api/v1/devices/odroid-test-001/stream-health"
        )
        response = client.get(
            "/api/v1/devices/odroid-test-001/stream-health", headers=admin
        )

    assert unauthorized.status_code == 401
    assert response.status_code == 200
    assert response.json()[0]["id"] == "salon-1"
    assert response.json()[0]["ok"] is True
    assert response.json()[0]["status_code"] == 200
    assert response.json()[0]["latency_ms"] == 37


def test_approved_device_receives_reboot_command_and_reports_result(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    admin = ADMIN
    device = {"Authorization": f"Bearer {DEVICE_TOKEN}"}
    with client:
        client.post("/api/v1/devices/heartbeat", headers=device, json=payload())
        client.post("/api/v1/devices/odroid-test-001/approve", headers=admin)
        queued = client.post(
            "/api/v1/devices/odroid-test-001/commands",
            headers=admin,
            json={"command": "reboot"},
        )
        heartbeat = client.post(
            "/api/v1/devices/heartbeat", headers=device, json=payload()
        )
        command_id = queued.json()["command_id"]
        result = client.post(
            f"/api/v1/devices/odroid-test-001/commands/{command_id}/result",
            headers=device,
            json={"ok": True, "message": "reboot requested"},
        )
        commands = client.get(
            "/api/v1/devices/odroid-test-001/commands", headers=admin
        )

    assert queued.status_code == 200
    assert heartbeat.json()["commands"][0]["command"] == "reboot"
    assert result.status_code == 204
    assert commands.json()[0]["status"] == "completed"


def test_admin_queues_hub_url_change_for_all_approved_devices(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    admin = ADMIN
    device = {"Authorization": f"Bearer {DEVICE_TOKEN}"}
    new_hub = "http://192.168.100.200:8788"
    with client:
        client.post("/api/v1/devices/heartbeat", headers=device, json=payload())
        client.post("/api/v1/devices/odroid-test-001/approve", headers=admin)
        queued = client.post(
            "/api/v1/fleet/hub-url", headers=admin, json={"hub_url": new_hub}
        )
        heartbeat = client.post(
            "/api/v1/devices/heartbeat", headers=device, json=payload()
        )

    assert queued.status_code == 200
    assert len(queued.json()) == 1
    assert queued.json()[0]["command"] == "hub_url_change"
    assert queued.json()[0]["hub_url"] == new_hub
    assert heartbeat.json()["commands"][0]["hub_url"] == new_hub


def test_hub_url_change_rejects_credentials_and_paths(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    with client:
        credentials = client.post(
            "/api/v1/fleet/hub-url",
            headers=ADMIN,
            json={"hub_url": "http://admin:secret@192.168.1.2:8788"},
        )
        path = client.post(
            "/api/v1/fleet/hub-url",
            headers=ADMIN,
            json={"hub_url": "http://192.168.1.2:8788/ui"},
        )

    assert credentials.status_code == 422
    assert path.status_code == 422


def test_inventory_handles_fifteen_discovered_devices(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    admin = ADMIN
    with client:
        for index in range(15):
            device_id = f"odroid-test-{index:03d}"
            item = payload(device_id)
            item["hostname"] = f"stream-{index + 1:02d}"
            item["status"]["hostname"] = item["hostname"]
            item["status"]["ip_addresses"] = [f"192.168.1.{50 + index}"]
            response = client.post(
                "/api/v1/devices/heartbeat",
                headers={
                    "Authorization": f"Bearer device-token-{index:02d}-with-enough-unique-characters"
                },
                json=item,
            )
            assert response.status_code == 200
        inventory = client.get("/api/v1/devices", headers=admin)

    assert inventory.status_code == 200
    assert len(inventory.json()) == 15
    assert all(device["online"] for device in inventory.json())


def test_admin_imports_lists_updates_and_deletes_stream_library(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    with client:
        unauthorized = client.get("/api/v1/stream-library")
        imported = client.post(
            "/api/v1/stream-library/import",
            headers=ADMIN,
            json={
                "items": [
                    {
                        "id": "anttron-01",
                        "url": "udp://@239.192.1.1:5001",
                        "seconds": 0,
                    },
                    {
                        "id": "mist-01",
                        "url": "udp://239.10.10.1:6000",
                        "seconds": 20,
                    },
                    {"id": "broken id", "url": "file:///tmp/video.mp4"},
                ]
            },
        )
        updated = client.post(
            "/api/v1/stream-library/import",
            headers=ADMIN,
            json={
                "items": [
                    {
                        "id": "mist-01",
                        "url": "udp://239.10.10.1:6000",
                        "seconds": 45,
                    },
                    {
                        "id": "duplicate-url",
                        "url": "udp://239.10.10.1:6000",
                        "seconds": 20,
                    },
                ]
            },
        )
        library = client.get("/api/v1/stream-library", headers=ADMIN)
        bulk_deleted = client.post(
            "/api/v1/stream-library/bulk-delete",
            headers=ADMIN,
            json={"ids": ["anttron-01", "missing-stream"]},
        )
        remaining = client.get("/api/v1/stream-library", headers=ADMIN)
        empty_bulk = client.post(
            "/api/v1/stream-library/bulk-delete", headers=ADMIN, json={"ids": []}
        )

    assert unauthorized.status_code == 401
    assert imported.status_code == 200
    assert len(imported.json()["imported"]) == 2
    assert imported.json()["imported"][0]["url"] == "udp://239.192.1.1:5001"
    assert len(imported.json()["errors"]) == 1
    assert imported.json()["errors"][0]["index"] == 2
    assert updated.status_code == 200
    assert updated.json()["imported"][0]["seconds"] == 45
    assert len(updated.json()["errors"]) == 1
    assert "already registered" in updated.json()["errors"][0]["message"]
    assert library.status_code == 200
    assert [item["id"] for item in library.json()] == ["anttron-01", "mist-01"]
    assert next(item for item in library.json() if item["id"] == "mist-01")["seconds"] == 45
    assert bulk_deleted.status_code == 200
    assert bulk_deleted.json() == {
        "deleted": ["anttron-01"],
        "missing": ["missing-stream"],
    }
    assert [item["id"] for item in remaining.json()] == ["mist-01"]
    assert empty_bulk.status_code == 422
