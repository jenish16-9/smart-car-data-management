import io
import wave
from datetime import UTC, datetime

from app.core.config import settings
from app.services import audio_classifier, notification_service
from app.services.audio_classifier import AudioClassificationResult


def wav_bytes() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16_000)
        wav.writeframes(b"\x00\x00" * 1600)
    return buffer.getvalue()


async def register_device(client, headers, vehicle, hardware_id="AUDIO-SIM-1") -> dict:
    response = await client.post(
        f"/vehicles/{vehicle['id']}/devices",
        json={"hardware_id": hardware_id, "name": "Demo microphone", "firmware_version": "1.0"},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


def fake_result() -> AudioClassificationResult:
    return AudioClassificationResult(
        event_type="glass_breaking",
        confidence=0.91,
        model_version="baseline-test-1",
        processing_timestamp=datetime.now(UTC),
        model_name="test-classifier",
        processing_time_ms=12,
    )


async def test_simulated_edge_audio_and_owner_email_preferences(client, admin_headers, user_headers, monkeypatch):
    monkeypatch.setattr(audio_classifier, "classify_audio", lambda _audio: fake_result())
    monkeypatch.setattr(settings, "alert_smtp_host", "smtp.invalid")
    monkeypatch.setattr(settings, "alert_email_from", "alerts@example.com")
    deliveries = []

    def capture_email(email, alert, code):
        deliveries.append((email, alert.is_simulation, code))

    monkeypatch.setattr(notification_service, "_send_email", capture_email)
    owner = (await client.get("/users/me", headers=user_headers)).json()
    vehicle = await client.post(
        "/vehicles",
        json={"vehicle_code": "EDGE-1", "vehicle_type": "Sedan", "owner_id": owner["id"]},
        headers=admin_headers,
    )
    assert vehicle.status_code == 201, vehicle.text
    device = await register_device(client, admin_headers, vehicle.json())
    device_headers = {"X-Device-Key": device["device_key"]}
    path = f"/devices/{device['id']}/simulated-edge-audio"
    preferences = "/vehicles/EDGE-1/alert-subscription"
    files = {"audio": ("glass.wav", wav_bytes(), "audio/wav")}

    assert (await client.post(path, headers=user_headers, files=files)).status_code == 401
    assert (await client.post(path, headers={"X-Device-Key": "bad"}, files=files)).status_code == 403
    beat = await client.post(f"/devices/{device['id']}/heartbeat", json={}, headers=device_headers)
    assert beat.status_code == 200, beat.text
    assert beat.json()["state"] == "ONLINE"
    assert (await client.get(preferences, headers=user_headers)).json()["email_enabled"] is False
    assert (await client.put(preferences, headers=user_headers, json={"event_types": ["made_up"]})).status_code == 422

    for accepts_demo, categories, expected_deliveries in [
        (False, [], 0),
        (True, ["crash"], 0),
        (True, ["glass_breaking"], 1),
        (True, [], 2),
    ]:
        saved = await client.put(
            preferences,
            headers=user_headers,
            json={"email_enabled": True, "include_simulations": accepts_demo, "event_types": categories},
        )
        assert saved.status_code == 200, saved.text
        event = await client.post(path, headers=device_headers, files=files)
        assert event.status_code == 200, event.text
        assert event.json()["isSimulation"] and event.json()["alertId"]
        assert len(deliveries) == expected_deliveries
    assert deliveries == [(owner["email"], True, "EDGE-1")] * 2
    assert (await client.delete(f"/devices/{device['id']}", headers=admin_headers)).status_code == 204
    assert (await client.post(path, headers=device_headers, files=files)).status_code == 409


async def test_alert_preferences_reject_unassigned_customer(client, user_headers, vehicle):
    path = f"/vehicles/{vehicle['id']}/alert-subscription"
    assert (await client.get(path, headers=user_headers)).status_code == 404
    assert (await client.put(path, headers=user_headers, json={"email_enabled": True})).status_code == 404


async def test_device_audio_upload_classifies_and_preserves_simulation(
    client, admin_headers, vehicle, mongo_db, monkeypatch
):
    device = await register_device(client, admin_headers, vehicle)
    monkeypatch.setattr(audio_classifier, "classify_audio", lambda _audio: fake_result())

    response = await client.post(
        f"/devices/{device['id']}/classify-audio",
        files={"audio": ("glass.wav", wav_bytes(), "audio/wav")},
        data={"location": "Parking garage"},
        headers=admin_headers,
    )

    assert response.status_code == 200, response.text
    event = response.json()
    assert event["vehicleId"] == vehicle["vehicle_code"]
    assert event["deviceId"] == device["id"]
    assert event["eventType"] == "glass_breaking"
    assert event["confidence"] == 0.91
    assert event["severity"] == "high"
    assert event["location"] == "Parking garage"
    assert event["isSimulation"] is True
    assert event["modelVersion"] == "baseline-test-1"
    assert event["alertId"] is not None

    stored = await mongo_db["audio_analysis_results"].find_one({"event_id": event["eventId"]})
    assert stored["device_id"] == device["id"]
    assert stored["predicted_class"] == "glass_breaking"
    assert stored["is_simulation"] is True

    # Simulation analysis can be keyed only by event_id (there is no real audio record).
    await mongo_db["audio_analysis_results"].update_one(
        {"event_id": event["eventId"]}, {"$unset": {"audio_record_id": ""}}
    )

    detail = await client.get(f"/alerts/{event['alertId']}", headers=admin_headers)
    assert detail.status_code == 200, detail.text
    alert = detail.json()
    assert alert["is_simulation"] is True
    assert alert["simulation_event_id"] == event["eventId"]
    assert alert["audio_record_id"] is None
    assert alert["analysis"]["model_version"] == "baseline-test-1"
    assert alert["analysis"]["event_id"] == event["eventId"]
    classified = await client.get("/analytics/classifications", headers=admin_headers)
    assert classified.status_code == 200, classified.text
    assert classified.json()[0]["alert_id"] == event["alertId"]
    assert classified.json()[0]["alert_status"] == "open"


async def test_audio_model_discovery_and_selection_validation(client, admin_headers, vehicle):
    models = await client.get("/devices/audio-models", headers=admin_headers)
    assert models.status_code == 200
    assert models.json()[0]["id"] == "default"
    assert {"name", "version", "available"} <= models.json()[0].keys()

    device = await register_device(client, admin_headers, vehicle, "AUDIO-MODEL-SELECT")
    unsupported = await client.post(
        f"/devices/{device['id']}/classify-audio",
        files={"audio": ("demo.wav", wav_bytes(), "audio/wav")},
        data={"model_id": "future-model"},
        headers=admin_headers,
    )
    assert unsupported.status_code == 422
    assert unsupported.json()["detail"] == "Audio classification failed: Unsupported audio model: future-model"


async def test_device_audio_upload_enforces_access_format_and_lifecycle(
    client, admin_headers, user_headers, vehicle, monkeypatch
):
    device = await register_device(client, admin_headers, vehicle, "AUDIO-SIM-2")
    monkeypatch.setattr(audio_classifier, "classify_audio", lambda _audio: fake_result())
    endpoint = f"/devices/{device['id']}/classify-audio"

    forbidden = await client.post(
        endpoint,
        files={"audio": ("demo.wav", wav_bytes(), "audio/wav")},
        headers=user_headers,
    )
    assert forbidden.status_code == 403

    invalid = await client.post(
        endpoint,
        files={"audio": ("demo.txt", b"not audio", "text/plain")},
        headers=admin_headers,
    )
    assert invalid.status_code == 422

    await client.patch(endpoint.removesuffix("/classify-audio"), json={"state": "DISABLED"}, headers=admin_headers)
    disabled = await client.post(
        endpoint,
        files={"audio": ("demo.wav", wav_bytes(), "audio/wav")},
        headers=admin_headers,
    )
    assert disabled.status_code == 409
    assert "Disabled device" in disabled.json()["detail"]

    await client.patch(endpoint.removesuffix("/classify-audio"), json={"state": "RETIRED"}, headers=admin_headers)
    retired = await client.post(
        endpoint,
        files={"audio": ("demo.wav", wav_bytes(), "audio/wav")},
        headers=admin_headers,
    )
    assert retired.status_code == 409
    assert "Retired device" in retired.json()["detail"]


async def test_device_audio_upload_reports_classifier_failure(client, admin_headers, vehicle, monkeypatch):
    device = await register_device(client, admin_headers, vehicle, "AUDIO-SIM-3")

    def fail(_audio: bytes):
        raise RuntimeError("model artifact unavailable")

    monkeypatch.setattr(audio_classifier, "classify_audio", fail)
    response = await client.post(
        f"/devices/{device['id']}/classify-audio",
        files={"audio": ("demo.wav", wav_bytes(), "audio/wav")},
        headers=admin_headers,
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "Audio classification failed: model artifact unavailable"


async def test_normal_simulation_does_not_raise_alert(client, admin_headers, vehicle, monkeypatch):
    device = await register_device(client, admin_headers, vehicle, "AUDIO-SIM-4")
    normal = AudioClassificationResult(
        event_type="normal",
        confidence=0.98,
        model_version="baseline-test-1",
        processing_timestamp=datetime.now(UTC),
        model_name="test-classifier",
        processing_time_ms=5,
    )
    monkeypatch.setattr(audio_classifier, "classify_audio", lambda _audio: normal)
    response = await client.post(
        f"/devices/{device['id']}/classify-audio",
        files={"audio": ("normal.wav", wav_bytes(), "audio/wav")},
        headers=admin_headers,
    )
    assert response.status_code == 200
    assert response.json()["alertId"] is None
    assert (await client.get("/alerts", headers=admin_headers)).json() == []
