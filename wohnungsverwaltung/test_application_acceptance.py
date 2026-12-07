from io import BytesIO
from smtplib import SMTPException
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfWriter

from .access import ROLE_APPLICANT, ROLE_EMPLOYEE
from .models import (
    AbnahmeStatus,
    ApplicationReviewEvent,
    Bewerbung,
    BewerbungStatus,
    Person,
    Protokoll,
    ProtokollStatus,
    ProtokollTyp,
    UebergabeStatus,
    Wohnung,
)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class ApplicationAcceptanceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.employee = get_user_model().objects.create_user("employee@example.test")
        cls.employee.groups.add(Group.objects.get(name=ROLE_EMPLOYEE))
        cls.applicant = get_user_model().objects.create_user("login@example.test")
        cls.applicant.groups.add(Group.objects.get(name=ROLE_APPLICANT))
        cls.person = Person.objects.create(
            user=cls.applicant, vorname="Test", nachname="Person", email="recipient@example.test"
        )
        cls.application = Bewerbung.objects.create(
            person=cls.person,
            wohnung=Wohnung.objects.create(gebaeudenummer="1", wohnungsnummer="04"),
            main_application_unlocked=True,
            submitted_at=timezone.now(),
        )

    def url(self, action):
        return reverse(
            f"wohnungsverwaltung:employee_application_{action}", args=[self.application.pk]
        )

    @staticmethod
    def pdf():
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        data = BytesIO()
        writer.write(data)
        return SimpleUploadedFile("contract.pdf", data.getvalue(), "application/pdf")

    def accept(self):
        response = self.client.post(self.url("accept"), follow=True)
        self.assertContains(response, "Bewerbung angenommen")
        self.application.refresh_from_db()
        self.assertIsNotNone(self.application.accepted_at)

    def contract_data(self, response=None, **changes):
        if response is None:
            response = self.client.get(self.url("detail"))
        form = response.context["contract_form"]
        data = {
            "contract": self.pdf(),
            "recipient_confirmation": form["recipient_confirmation"].value(),
        }
        data.update(changes)
        return data

    def test_address_change_requires_confirmation_again_before_any_mail_is_sent(self):
        self.client.force_login(self.employee)
        self.accept()
        data = self.contract_data()
        Person.objects.filter(pk=self.person.pk).update(email="new-recipient@example.test")
        response = self.client.post(self.url("send_contract"), data)
        self.assertContains(response, "Empfängeradresse hat sich geändert", status_code=409)
        self.assertContains(response, "new-recipient@example.test", status_code=409)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(
            self.application.review_events.filter(
                kind__in=["contract_sent", "contract_failed"]
            ).exists()
        )
        self.assertRedirects(
            self.client.post(self.url("send_contract"), self.contract_data(response)),
            self.url("detail"),
        )
        self.assertEqual(mail.outbox[0].to, ["new-recipient@example.test"])
        status_url = "http://testserver" + reverse("wohnungsverwaltung:pre_application_list")
        self.assertIn(f"Bewerbungsstatus öffnen: {status_url}", mail.outbox[0].body)
        self.assertNotIn("text/html", mail.outbox[0].message().as_string())
        self.assertEqual(mail.outbox[0].attachments[0].filename, "Mietvertrag.pdf")

    def test_missing_tampered_or_other_application_confirmation_cannot_send(self):
        self.client.force_login(self.employee)
        self.accept()
        token = self.contract_data()["recipient_confirmation"]
        other = Bewerbung.objects.create(
            person=Person.objects.create(
                vorname="Weitere", nachname="Person", email="other@example.test"
            ),
            wohnung=Wohnung.objects.create(gebaeudenummer="1", wohnungsnummer="05"),
            accepted_at=timezone.now(),
            submitted_at=timezone.now(),
        )
        other_response = self.client.get(
            reverse("wohnungsverwaltung:employee_application_detail", args=[other.pk])
        )
        other_token = other_response.context["contract_form"]["recipient_confirmation"].value()
        for confirmation, status in ((None, 400), (token + "tampered", 400), (other_token, 409)):
            with self.subTest(confirmation=confirmation):
                data = {"contract": self.pdf()}
                if confirmation is not None:
                    data["recipient_confirmation"] = confirmation
                response = self.client.post(self.url("send_contract"), data)
                self.assertEqual(response.status_code, status)
                if status == 400:
                    self.assertContains(response, "Seite neu", status_code=400)
        self.assertEqual(mail.outbox, [])

    def test_recipient_changed_during_pdf_validation_is_rechecked(self):
        from .forms import RentalContractForm

        self.client.force_login(self.employee)
        self.accept()
        data = self.contract_data()
        clean_contract = RentalContractForm.clean_contract

        def change_address(form):
            upload = clean_contract(form)
            Person.objects.filter(pk=self.person.pk).update(
                email="changed-during-validation@example.test"
            )
            return upload

        with patch.object(RentalContractForm, "clean_contract", change_address):
            self.assertEqual(self.client.post(self.url("send_contract"), data).status_code, 409)
        self.assertEqual(mail.outbox, [])

    def test_changed_person_requires_confirmation_even_when_email_is_unchanged(self):
        self.client.force_login(self.employee)
        self.accept()
        data = self.contract_data()
        Person.objects.filter(pk=self.person.pk).update(email="previous-person@example.test")
        replacement = Person.objects.create(
            vorname="Andere", nachname="Person", email=self.person.email
        )
        Bewerbung.objects.filter(pk=self.application.pk).update(person=replacement)
        self.assertEqual(self.client.post(self.url("send_contract"), data).status_code, 409)
        self.assertEqual(mail.outbox, [])

    def test_comparison_and_send_use_the_same_captured_recipient(self):
        from django.core.validators import validate_email

        self.client.force_login(self.employee)
        self.accept()
        data = self.contract_data()

        def validate_then_change_address(recipient):
            validate_email(recipient)
            Person.objects.filter(pk=self.person.pk).update(
                email="changed-after-comparison@example.test"
            )

        with patch(
            "wohnungsverwaltung.views.validate_email", side_effect=validate_then_change_address
        ):
            self.assertRedirects(
                self.client.post(self.url("send_contract"), data), self.url("detail")
            )
        self.assertEqual(mail.outbox[0].to, [self.person.email])

    def test_employee_can_accept_once_and_see_acceptance_again(self):
        self.client.force_login(self.employee)
        self.assertContains(self.client.get(self.url("detail")), "Bewerbung annehmen")
        self.accept()
        accepted_at = self.application.accepted_at
        self.accept()
        self.assertEqual(self.application.accepted_at, accepted_at)
        self.assertEqual(
            self.application.review_events.filter(
                kind=ApplicationReviewEvent.Kind.ACCEPTED
            ).count(),
            1,
        )
        self.client.logout()
        self.client.force_login(self.employee)
        self.assertContains(self.client.get(self.url("detail")), "Bewerbung angenommen")

    def test_contract_goes_only_to_the_application_recipient(self):
        self.client.force_login(self.employee)
        self.accept()
        self.person.refresh_from_db()
        self.assertEqual(self.person.wohnung_id, self.application.wohnung_id)
        self.assertEqual(self.application.get_next_actor_display(), "Verwaltung")
        repeat_data = self.contract_data()
        contract = self.pdf()
        contents = contract.read()
        contract.seek(0)
        response = self.client.post(
            self.url("send_contract"),
            self.contract_data(contract=contract, recipient="wrong@example.test"),
            follow=True,
        )
        self.assertContains(response, "Mietvertrag wurde zum Versand übergeben")
        self.assertContains(response, "Mietvertrag zum Versand übergeben")
        self.assertEqual(self.application.get_next_actor_display(), "Bewerber")
        self.assertIn("unterschreiben", self.application.get_applicant_next_step())
        self.assertNotContains(response, "Mietvertrag senden")
        repeat = self.client.post(self.url("send_contract"), repeat_data, follow=True)
        self.assertContains(repeat, "bereits zum Versand übergeben")
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, [self.person.email])
        self.assertEqual(message.attachments, [("Mietvertrag.pdf", contents, "application/pdf")])
        self.assertTrue(
            self.application.review_events.filter(
                kind=ApplicationReviewEvent.Kind.CONTRACT_SENT
            ).exists()
        )

    def test_applicant_can_submit_signed_contract_once_after_dispatch(self):
        self.client.force_login(self.employee)
        self.accept()
        self.client.post(self.url("send_contract"), self.contract_data())
        upload = reverse(
            "wohnungsverwaltung:applicant_contract_return_upload", args=[self.application.pk]
        )
        download = reverse(
            "wohnungsverwaltung:employee_returned_contract_download", args=[self.application.pk]
        )
        self.client.force_login(self.applicant)
        applicant_page = reverse(
            "wohnungsverwaltung:main_application_status", args=[self.application.pk]
        )
        self.assertContains(self.client.get(applicant_page), "Mietvertrag einreichen")
        self.assertEqual(self.client.get(download).status_code, 403)
        invalid = SimpleUploadedFile("vertrag.pdf", b"kein PDF", "application/pdf")
        self.client.post(upload, {"contract": invalid})
        self.assertFalse(hasattr(self.application, "returned_contract"))
        pdf = self.pdf()
        expected = pdf.read()
        pdf.seek(0)
        for contract in (pdf, self.pdf()):
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.client.post(upload, {"contract": contract}).status_code, 302)
        self.application.refresh_from_db()
        self.assertEqual(self.application.get_next_actor_display(), "Verwaltung")
        self.assertNotContains(self.client.get(applicant_page), "Mietvertrag einreichen")
        self.assertEqual(
            self.application.review_events.filter(kind="contract_return_recorded").count(), 1
        )
        self.client.force_login(self.employee)
        response = self.client.get(download)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), expected)
        page = self.client.get(self.url("detail"))
        self.assertContains(page, "Leer lassen, um den eingereichten Vertrag zu übernehmen")
        completion = reverse(
            "wohnungsverwaltung:employee_rental_complete", args=[self.application.pk]
        )
        self.assertContains(
            self.client.post(
                completion,
                {
                    "account": self.applicant.pk,
                    "assignment_confirmation": page.context["rental_form"][
                        "assignment_confirmation"
                    ].value(),
                },
                follow=True,
            ),
            "Vermietung abgeschlossen",
        )
        self.application.refresh_from_db()
        self.assertEqual(bytes(self.application.rental.contract_pdf), expected)

    def test_legacy_contract_return_blocks_dispatch(self):
        self.client.force_login(self.employee)
        self.accept()
        data = self.contract_data()
        self.application.review_events.create(
            kind=ApplicationReviewEvent.Kind.CONTRACT_RETURN_RECORDED
        )
        response = self.client.post(self.url("send_contract"), data, follow=True)
        self.assertContains(response, "Der Vertragsrücklauf wurde bereits erfasst")
        self.assertNotContains(response, "Mietvertrag senden")
        self.assertEqual(mail.outbox, [])
        self.assertFalse(
            self.application.review_events.filter(
                kind=ApplicationReviewEvent.Kind.CONTRACT_SENT
            ).exists()
        )

    def test_withdrawal_preserves_assignment_for_unfinished_handover(self):
        withdraw = reverse("wohnungsverwaltung:application_withdraw", args=[self.application.pk])
        for status in (ProtokollStatus.OPEN, ProtokollStatus.BLOCKED):
            with self.subTest(status=status), transaction.atomic():
                self.client.force_login(self.employee)
                self.accept()
                self.person.refresh_from_db()
                protocol = Protokoll.objects.create(
                    person=self.person,
                    wohnung=self.application.wohnung,
                    status=status,
                    protokoll_typ=ProtokollTyp.MOVE_IN,
                    uebergabe_status=UebergabeStatus.RENOVATED,
                    abnahme_status=AbnahmeStatus.ACCEPTED,
                )
                self.client.force_login(self.applicant)
                self.assertEqual(self.client.post(withdraw).status_code, 302)
                self.person.refresh_from_db()
                self.application.refresh_from_db()
                self.assertEqual(self.person.wohnung_id, protocol.wohnung_id)
                self.assertIsNotNone(self.application.interest_withdrawn_at)
                if status == ProtokollStatus.OPEN:
                    self.client.force_login(self.employee)
                    edit = reverse("wohnungsverwaltung:handover_protocol_edit", args=[protocol.pk])
                    form = self.client.get(edit).context["form"]
                    self.assertIn(self.person, form.fields["person"].queryset)
                transaction.set_rollback(True)

    def test_failed_delivery_does_not_report_success_and_can_be_retried(self):
        self.client.force_login(self.employee)
        self.accept()
        for failure in ({"side_effect": SMTPException}, {"return_value": 0}):
            with (
                self.subTest(failure=failure),
                patch("django.core.mail.EmailMessage.send", **failure),
            ):
                response = self.client.post(
                    self.url("send_contract"), self.contract_data(), follow=True
                )
                self.assertContains(response, "Der Mietvertrag konnte nicht versendet werden")
                self.assertNotContains(response, "Mietvertrag wurde zum Versand übergeben")
        self.assertEqual(
            self.application.review_events.filter(
                kind=ApplicationReviewEvent.Kind.CONTRACT_FAILED
            ).count(),
            2,
        )
        self.assertFalse(
            self.application.review_events.filter(
                kind=ApplicationReviewEvent.Kind.CONTRACT_SENT
            ).exists()
        )
        response = self.client.post(self.url("send_contract"), self.contract_data(), follow=True)
        self.assertContains(response, "Mietvertrag wurde zum Versand übergeben")

    def test_console_file_and_dummy_backends_do_not_receive_contracts(self):
        self.client.force_login(self.employee)
        self.accept()
        for backend in ("console", "filebased", "dummy"):
            with (
                self.subTest(backend=backend),
                self.settings(EMAIL_BACKEND=f"django.core.mail.backends.{backend}.EmailBackend"),
                patch("django.core.mail.EmailMessage.send") as send,
            ):
                response = self.client.post(
                    self.url("send_contract"), self.contract_data(), follow=True
                )
                self.assertContains(response, "Der E-Mail-Versand für Mietverträge ist nicht aktiv")
                send.assert_not_called()

    def test_unsubmitted_closed_and_withdrawn_applications_cannot_be_accepted(self):
        self.client.force_login(self.employee)
        for fields in (
            {"submitted_at": None},
            {"status": BewerbungStatus.DECLINED},
            {"interest_withdrawn_at": timezone.now()},
        ):
            with self.subTest(fields=fields):
                Bewerbung.objects.filter(pk=self.application.pk).update(
                    **(
                        {
                            "submitted_at": timezone.now(),
                            "status": BewerbungStatus.OPEN,
                            "interest_withdrawn_at": None,
                        }
                        | fields
                    )
                )
                response = self.client.post(self.url("accept"), follow=True)
                self.assertContains(response, "kann nicht angenommen werden")
                self.application.refresh_from_db()
                self.assertIsNone(self.application.accepted_at)

    def test_contract_requires_an_active_acceptance_and_a_valid_pdf(self):
        self.client.force_login(self.employee)
        response = self.client.post(self.url("send_contract"), self.contract_data(), follow=True)
        self.assertContains(response, "Versand ist nur für eine angenommene Bewerbung möglich")
        self.accept()
        for upload in (
            SimpleUploadedFile("invalid.pdf", b"%PDF-1.7\n%%EOF", "application/pdf"),
            SimpleUploadedFile("large.pdf", b"x" * (5 * 1024 * 1024 + 1), "application/pdf"),
        ):
            with self.subTest(upload=upload.name):
                response = self.client.post(
                    self.url("send_contract"), self.contract_data(contract=upload)
                )
                self.assertEqual(response.status_code, 400)
        Bewerbung.objects.filter(pk=self.application.pk).update(
            interest_withdrawn_at=timezone.now()
        )
        response = self.client.post(self.url("send_contract"), self.contract_data(), follow=True)
        self.assertContains(response, "Versand ist nur für eine angenommene Bewerbung möglich")
        self.assertEqual(mail.outbox, [])

    def test_actions_require_employee_and_post_with_csrf(self):
        for action in ("accept", "send_contract"):
            with self.subTest(action=action):
                url = self.url(action)
                self.client.logout()
                self.assertEqual(self.client.post(url).status_code, 302)
                self.client.force_login(self.applicant)
                self.assertEqual(self.client.post(url).status_code, 403)
                employee_client = Client(enforce_csrf_checks=True)
                employee_client.force_login(self.employee)
                self.assertEqual(employee_client.get(url).status_code, 405)
                self.assertEqual(employee_client.post(url).status_code, 403)
