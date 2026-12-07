"""Delivery of committed decision and completion notifications."""

import logging
from contextlib import ExitStack
from functools import partial
from smtplib import SMTPRecipientsRefused, SMTPResponseException
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.db import transaction
from django.urls import reverse

from .access import EMPLOYEE_ACCESS_PERMISSION, TENANT_ACCESS_PERMISSION
from .handover_export import read_archived_pdf
from .models import (
    ApplicationReviewEvent,
    Bewerbung,
    BewerbungStatus,
    DecisionNotification,
    GlobalSettings,
    Protokoll,
    ProtokollStatus,
    Rental,
)
from .notification_locks import application_notification_handoff
from .notification_preferences import USER_MAIL_TYPES, mail_allowed
from .open_step_reminders import REMINDER_TYPES, reminder_message
from .staff_digest import DIGEST_KIND, digest_message

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
INACTIVE_BACKENDS = {
    "django.core.mail.backends.console.EmailBackend",
    "django.core.mail.backends.dummy.EmailBackend",
    "django.core.mail.backends.filebased.EmailBackend",
}


def _application_message(notice, recipient):
    application = Bewerbung.objects.filter(pk=notice.object_id).select_related("person").first()
    if application is None:
        return None
    if notice.kind == "rental_completed":
        rental = Rental.objects.for_tenant(recipient).filter(application=application).first()
        if (
            rental
            and str(rental.pk) == notice.version
            and rental.contract_pdf
            and recipient.has_perm(TENANT_ACCESS_PERMISSION)
            and application.person.wohnung_id == rental.wohnung_id
        ):
            return (
                "Ihre Vermietung ist abgeschlossen",
                f"Die Vermietung für {application.wohnung} ist abgeschlossen. "
                "Ihr Mietvertrag ist in Ihrem Konto verfügbar.",
                "Mietvertrag im Konto öffnen",
                reverse("wohnungsverwaltung:tenant_rental_contract", args=[application.pk]),
            )
        return None
    if notice.kind == "contract_return_recorded":
        event = application.review_events.filter(
            kind=ApplicationReviewEvent.Kind.CONTRACT_RETURN_RECORDED
        ).first()
        if (
            event
            and str(event.pk) == notice.version
            and recipient.has_perm(EMPLOYEE_ACCESS_PERMISSION)
            and application.acceptance_eligible
            and application.accepted_at
            and not Rental.objects.filter(application=application).exists()
        ):
            return (
                "Mietvertrag zurückerhalten",
                f"Der Vertragsrücklauf von {application.person} für {application.wohnung} wurde "
                "erfasst. Prüfen Sie den Vertrag und schließen Sie die Vermietung ab, "
                "sobald alle Voraussetzungen erfüllt sind.",
                "Bewerbung in der Verwaltung öffnen",
                reverse("wohnungsverwaltung:employee_application_detail", args=[application.pk]),
            )
        return None
    if notice.kind == "application_withdrawn":
        if str(application.interest_withdrawn_at) == notice.version and recipient.has_perm(
            EMPLOYEE_ACCESS_PERMISSION
        ):
            name = str(application.person).strip()
            withdrawal = (
                f"{name} hat die Bewerbung zurückgezogen."
                if name
                else "Die Bewerbung wurde zurückgezogen."
            )
            return (
                "Bewerbung zurückgezogen",
                f"{withdrawal} Wohnung: {application.wohnung}. Prüfen Sie den Vorgang, "
                "falls bereits weitere Schritte für diese Bewerbung geplant waren.",
                "Bewerbung in der Verwaltung öffnen",
                reverse("wohnungsverwaltung:employee_application_detail", args=[application.pk]),
            )
        return None
    if application.person.user_id != recipient.pk or application.interest_withdrawn_at:
        return None
    if notice.kind == "application_rejected":
        rejection = application.review_events.filter(
            kind__in=(
                ApplicationReviewEvent.Kind.OCCUPANCY_DECLINED,
                ApplicationReviewEvent.Kind.UNIT_RENTED_DECLINED,
            ),
        ).first()
        if (
            application.status == BewerbungStatus.DECLINED
            and rejection is not None
            and str(rejection.pk) == notice.version
        ):
            body = f"Ihre Bewerbung für {application.wohnung} wurde abgelehnt."
            if rejection.kind == ApplicationReviewEvent.Kind.UNIT_RENTED_DECLINED:
                body = (
                    f"{application.wohnung} wurde anderweitig vermietet. "
                    "Ihre Bewerbung ist damit abgeschlossen."
                )
            return (
                "Entscheidung zu Ihrer Bewerbung",
                f"{body} Sie müssen nichts tun. Den Status sehen Sie unter „Meine Bewerbungen“.",
                "Meine Bewerbungen öffnen",
                reverse("wohnungsverwaltung:pre_application_list"),
            )
        return None
    if (
        application.acceptance_eligible
        and application.main_application_accessible
        and str(application.accepted_at) == notice.version
        and not Rental.objects.filter(application=application).exists()
        and not application.review_events.filter(
            kind=ApplicationReviewEvent.Kind.CONTRACT_SENT,
            created_at__gte=application.accepted_at,
        ).exists()
    ):
        return (
            "Ihre Bewerbung wurde angenommen",
            f"Die Verwaltung hat Ihre Bewerbung für {application.wohnung} angenommen. "
            "Warten Sie auf den Mietvertrag. "
            "Den aktuellen Stand können Sie in Ihrer Bewerbung einsehen.",
            "Eigene Hauptbewerbung öffnen",
            reverse("wohnungsverwaltung:main_application_status", args=[application.pk]),
        )
    return None


def _message(notice, recipient):
    if notice.kind != "handover_finalized":
        return _application_message(notice, recipient)
    if not recipient.has_perm(TENANT_ACCESS_PERMISSION):
        return None
    protocol = Protokoll.objects.filter(
        pk=notice.object_id, status=ProtokollStatus.SIGNED, person__user=recipient
    ).first()
    if (
        not protocol
        or not protocol.dokument_pfad
        or protocol.dokument_hash_sha256 != notice.version
    ):
        return None
    try:
        read_archived_pdf(protocol)
    except (OSError, ValueError):
        return None
    return (
        "Ihr Übergabeprotokoll ist verfügbar",
        "Das Übergabeprotokoll wurde abgeschlossen. Sie können jetzt Ihr PDF abrufen.",
        "Übergabeprotokoll als PDF öffnen",
        reverse("wohnungsverwaltung:handover_protocol_pdf", args=[protocol.pk]),
    )


def _eligible_message(notice, recipient):
    if settings.DEMO_MODE or settings.EMAIL_BACKEND in INACTIVE_BACKENDS:
        return None
    if notice.kind == DIGEST_KIND:
        return digest_message(notice, recipient)
    if notice.kind in REMINDER_TYPES:
        return reminder_message(notice, recipient)
    if not mail_allowed(recipient, notice.kind):
        return None
    return _message(notice, recipient)


def queue_decision_notification(kind, object_id, version, recipient_id=None, *, origin=""):
    """Call inside the transaction that records the business event."""
    accounts = get_user_model().objects
    recipients = (
        accounts.with_perm(EMPLOYEE_ACCESS_PERMISSION)
        if kind in {"application_withdrawn", "contract_return_recorded"}
        else accounts.filter(pk=recipient_id)
    )
    if kind in USER_MAIL_TYPES:
        GlobalSettings.objects.select_for_update().get_or_create(pk=1)
    recipient_ids = list(recipients.order_by("pk").values_list("pk", flat=True))
    for account_id in recipient_ids:
        # The personal settings view locks the same account before writing an opt-out.
        recipient = accounts.select_for_update().filter(pk=account_id).first()
        if recipient is None:
            continue
        notice = DecisionNotification(
            kind=kind,
            object_id=object_id,
            version=str(version),
            recipient=recipient,
            origin=origin,
        )
        if not _eligible_message(notice, recipient):
            notice.status = DecisionNotification.Status.SUPPRESSED
        notice, created = DecisionNotification.objects.get_or_create(
            kind=kind,
            object_id=object_id,
            version=notice.version,
            recipient=recipient,
            defaults={"origin": notice.origin, "status": notice.status},
        )
        if created and notice.status == DecisionNotification.Status.PENDING:
            transaction.on_commit(partial(deliver_decision_notification, notice.pk), robust=True)


def deliver_decision_notification(notice_id):
    initial = (
        DecisionNotification.objects.filter(pk=notice_id)
        .values("kind", "object_id", "task_versions")
        .first()
    )
    if initial is None:
        return
    if initial["kind"] == "handover_finalized":
        _deliver_decision_notification(notice_id)
    else:
        application_ids = (
            sorted(initial["task_versions"])
            if initial["kind"] == DIGEST_KIND
            else [initial["object_id"]]
        )
        with ExitStack() as locks:
            for application_id in application_ids:
                locks.enter_context(application_notification_handoff(application_id))
            _deliver_decision_notification(notice_id)


def _deliver_decision_notification(notice_id):
    states = DecisionNotification.Status
    with transaction.atomic():
        notice = DecisionNotification.objects.select_for_update().filter(pk=notice_id).first()
        if not notice or notice.status not in (states.PENDING, states.RETRY):
            return
        recipient = notice.recipient
        message = _eligible_message(notice, recipient)
        origin = (notice.origin or settings.DECISION_NOTIFICATION_ORIGIN).rstrip("/")
        if not message:
            notice.status = states.SUPPRESSED
            notice.save(update_fields=["status"])
            return
        parsed = urlsplit(origin)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return
        notice.status = states.SENDING
        notice.attempts += 1
        notice.save(update_fields=["status", "attempts"])

    subject, body, link_label, path = message
    link_url = f"{origin}{path}"
    if path:
        body = f"{body}\n\n{link_label}: {link_url}"
    # Read current access and settings outside the reservation transaction.
    current = (
        DecisionNotification.objects.filter(pk=notice.pk, status=states.SENDING)
        .select_related("recipient")
        .first()
    )
    if current is None:
        return
    current_message = _eligible_message(current, current.recipient)
    if current_message is None or (path and current_message != message):
        DecisionNotification.objects.filter(pk=notice.pk, status=states.SENDING).update(
            status=states.SUPPRESSED
        )
        return
    if not DecisionNotification.objects.filter(pk=notice.pk, status=states.SENDING).exists():
        return

    if current.kind == DIGEST_KIND:
        subject, body, _, _ = current_message
    outcome = states.FAILED
    try:
        if send_mail(
            subject,
            body,
            None,
            [current.recipient.email],
        ):
            outcome = states.SENT
    except (SMTPRecipientsRefused, SMTPResponseException, ConnectionRefusedError) as error:
        if _temporary_rejection(error) and notice.attempts < MAX_ATTEMPTS:
            outcome = states.RETRY
    except (OSError, ValueError):
        # A disconnect can occur after acceptance. Leave ambiguous outcomes for manual review.
        pass
    if outcome != states.SENT:
        logger.warning("Entscheidungsbenachrichtigung %s: %s", notice.pk, outcome)
    # Keep an opt-out terminal on failure. Record successful handoffs even if the
    # settings changed after SMTP had already started.
    statuses = (states.SENDING, states.SUPPRESSED) if outcome == states.SENT else (states.SENDING,)
    DecisionNotification.objects.filter(pk=notice.pk, status__in=statuses).update(status=outcome)


def _temporary_rejection(error):
    if isinstance(error, SMTPRecipientsRefused):
        return bool(error.recipients) and all(
            400 <= code < 500 for code, _ in error.recipients.values()
        )
    if isinstance(error, SMTPResponseException):
        return 400 <= error.smtp_code < 500
    return isinstance(error, ConnectionRefusedError)
