import smtplib
import ssl
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from app.core.config import settings
from app.models.alert import Alert
from app.models.common import utcnow
from app.services import alert_service, notification_service


@pytest.fixture
def smtp_clients(monkeypatch):
    monkeypatch.setattr(settings, "alert_smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "alert_smtp_username", "test-user")
    monkeypatch.setattr(settings, "alert_smtp_password", "test-password")
    monkeypatch.setattr(settings, "alert_email_from", "sender@example.com")
    client = MagicMock()
    client.__enter__.return_value = client
    starttls_factory = MagicMock(return_value=client)
    implicit_factory = MagicMock(return_value=client)
    monkeypatch.setattr(smtplib, "SMTP", starttls_factory)
    monkeypatch.setattr(smtplib, "SMTP_SSL", implicit_factory)
    return client, starttls_factory, implicit_factory


def _send():
    alert = Alert(is_simulation=True, event_type="screaming", severity="high", confidence=0.99, detected_at=utcnow())
    notification_service._send_email("owner@example.com", alert, "DEMO-1")


@pytest.mark.parametrize(("starttls", "port"), [(True, 587), (False, 465)])
def test_smtp_transport(monkeypatch, smtp_clients, starttls, port):
    client, starttls_factory, implicit_factory = smtp_clients
    monkeypatch.setattr(settings, "alert_smtp_starttls", starttls)
    monkeypatch.setattr(settings, "alert_smtp_port", port)

    _send()

    factory = starttls_factory if starttls else implicit_factory
    unused_factory = implicit_factory if starttls else starttls_factory
    unused_factory.assert_not_called()
    assert factory.call_args.args == ("smtp.example.com", port)
    context = client.starttls.call_args.kwargs["context"] if starttls else factory.call_args.kwargs["context"]
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    calls = [call[0] for call in client.method_calls]
    assert calls == (["starttls"] if starttls else []) + ["login", "send_message"]
    assert client.send_message.call_args.args[0]["Subject"] == "[Simulation] AudioGuard alert for DEMO-1"


def test_starttls_failure_does_not_send_credentials(monkeypatch, smtp_clients):
    client, _, _ = smtp_clients
    monkeypatch.setattr(settings, "alert_smtp_starttls", True)
    monkeypatch.setattr(settings, "alert_smtp_port", 587)
    client.starttls.side_effect = smtplib.SMTPNotSupportedError("STARTTLS unavailable")

    with pytest.raises(smtplib.SMTPNotSupportedError):
        _send()

    client.login.assert_not_called()
    client.send_message.assert_not_called()


@pytest.mark.parametrize(
    ("configured", "subscribe", "fail", "expected"),
    [
        (True, True, False, "email_sent"),
        (True, False, False, "email_skipped"),
        (False, True, False, "email_skipped"),
        (True, True, True, "email_failed"),
    ],
)
async def test_classified_alert_records_email_outcome(
    client, admin_headers, vehicle, sessionmaker, mongo_db, monkeypatch, configured, subscribe, fail, expected
):
    monkeypatch.setattr(settings, "alert_smtp_host", "smtp.example.com" if configured else "")
    monkeypatch.setattr(settings, "alert_email_from", "sender@example.com")
    sender = MagicMock(side_effect=smtplib.SMTPDataError(554, b"SMTP rejected the message") if fail else None)
    monkeypatch.setattr(notification_service, "_send_email", sender)
    if subscribe:
        response = await client.put(
            f"/vehicles/{vehicle['id']}/alert-subscription",
            headers=admin_headers,
            json={"email_enabled": True, "include_simulations": True},
        )
        assert response.status_code == 200, response.text

    async with sessionmaker() as session:
        alert = await alert_service.create_from_simulation(
            session,
            vehicle_id=UUID(vehicle["id"]),
            event_id=uuid4(),
            analysis={"predicted_class": "screaming", "confidence": 0.99},
            location=None,
        )
        alert_id = alert.id
        await session.commit()
        await notification_service.deliver_classified_alert(session, mongo_db, alert)

    detail = await client.get(f"/alerts/{alert_id}", headers=admin_headers)
    assert detail.status_code == 200, detail.text
    assert [action["action_type"] for action in detail.json()["actions"]] == ["created", expected]
    assert detail.json()["actions"][1]["notes"]
    assert sender.call_count == int(configured and subscribe)
