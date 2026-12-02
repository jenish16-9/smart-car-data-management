"""Per-account vehicle subscriptions and outbound email for classified alerts."""

import asyncio
import logging
import smtplib
import ssl
from email.message import EmailMessage
from uuid import UUID

from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import PyMongoError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ServiceError
from app.db.mongodb import ALERT_SUBSCRIPTIONS
from app.models.alert import Alert
from app.models.user import User
from app.repositories import alert_repository, user_repository, vehicle_repository
from app.schemas.subscription import AlertSubscription
from app.services import vehicle_service

logger = logging.getLogger(__name__)


async def subscription(
    session: AsyncSession,
    mongo: AsyncIOMotorDatabase,
    user: User,
    vehicle_ref: str,
    payload: AlertSubscription | None = None,
) -> AlertSubscription:
    vehicle = await vehicle_service.get_accessible(session, user, vehicle_ref)
    key = f"{vehicle.id}:{user.id}"
    try:
        if payload is not None:
            await mongo[ALERT_SUBSCRIPTIONS].replace_one(
                {"_id": key},
                {
                    "_id": key,
                    "vehicle_id": str(vehicle.id),
                    "user_id": str(user.id),
                    "preferences": payload.model_dump(mode="json"),
                },
                upsert=True,
            )
            return payload
        document = await mongo[ALERT_SUBSCRIPTIONS].find_one({"_id": key})
    except PyMongoError as exc:
        raise SubscriptionUnavailable("Alert preferences storage is unavailable") from exc
    return AlertSubscription.model_validate(document["preferences"]) if document else AlertSubscription()


class SubscriptionUnavailable(ServiceError):
    status_code = 503


def _send_email(recipient: str, alert: Alert, vehicle_code: str) -> None:
    message = EmailMessage()
    prefix = "[Simulation] " if alert.is_simulation else ""
    message["Subject"] = f"{prefix}AudioGuard alert for {vehicle_code}"
    message["From"] = settings.alert_email_from
    message["To"] = recipient
    message.set_content(
        f"Vehicle: {vehicle_code}\nCategory: {alert.event_type}\nSeverity: {alert.severity}\n"
        f"Confidence: {alert.confidence:.0%}\nDetected at: {alert.detected_at.isoformat()}"
    )
    context = ssl.create_default_context()
    host, port = settings.alert_smtp_host, settings.alert_smtp_port
    if settings.alert_smtp_starttls:
        connection = smtplib.SMTP(host, port, timeout=5)
    else:
        connection = smtplib.SMTP_SSL(host, port, timeout=5, context=context)
    with connection as client:
        if settings.alert_smtp_starttls:
            client.starttls(context=context)
        if settings.alert_smtp_username:
            client.login(settings.alert_smtp_username, settings.alert_smtp_password)
        client.send_message(message)


async def _delivery_outcome(session: AsyncSession, mongo: AsyncIOMotorDatabase, alert: Alert) -> tuple[str, str]:
    if not settings.alert_smtp_host or not settings.alert_email_from:
        return "email_skipped", "Email is not configured on this server."
    sent = failed = 0
    try:
        # A failed lookup can roll back to the savepoint and still leave room to record its outcome.
        async with session.begin_nested():
            vehicle = await vehicle_repository.get_by_ref(session, str(alert.vehicle_id))
            if vehicle is None or not vehicle.is_active:
                return "email_skipped", "The vehicle is no longer active."
            query = {"vehicle_id": str(vehicle.id), "preferences.email_enabled": True}
            async for document in mongo[ALERT_SUBSCRIPTIONS].find(query):
                prefs = AlertSubscription.model_validate(document["preferences"])
                if alert.is_simulation and not prefs.include_simulations:
                    continue
                if prefs.event_types and alert.event_type not in prefs.event_types:
                    continue
                recipient = await user_repository.get_by_id(session, UUID(document["user_id"]))
                if recipient is None or not await vehicle_repository.user_can_access(session, recipient, vehicle):
                    continue
                try:
                    await asyncio.to_thread(_send_email, recipient.email, alert, vehicle.vehicle_code)
                    sent += 1
                except (OSError, ValueError) as exc:
                    failed += 1
                    logger.warning("Alert %s email delivery failed (%s)", alert.id, type(exc).__name__)
    except (PyMongoError, SQLAlchemyError, ValueError) as exc:
        logger.warning("Alert %s notification lookup failed (%s)", alert.id, type(exc).__name__)
        return "email_failed", f"Subscription lookup failed. SMTP accepted {sent} email(s) before the failure."
    if failed:
        return "email_failed", f"SMTP accepted {sent} email(s); {failed} attempt(s) failed."
    if sent:
        return "email_sent", f"SMTP accepted {sent} email(s) for delivery."
    return "email_skipped", "No eligible email subscriptions matched this alert."


async def deliver_classified_alert(session: AsyncSession, mongo: AsyncIOMotorDatabase, alert: Alert) -> None:
    """Best-effort email and audit after the alert commits."""
    alert_id = alert.id
    try:
        action_type, notes = await _delivery_outcome(session, mongo, alert)
        await alert_repository.add_action(
            session, alert_id=alert_id, user_id=None, action_type=action_type, notes=notes
        )
        await session.commit()
    except SQLAlchemyError as exc:
        await session.rollback()
        logger.warning("Could not record alert %s email outcome (%s)", alert_id, type(exc).__name__)
