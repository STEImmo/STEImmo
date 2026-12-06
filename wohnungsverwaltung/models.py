import hashlib
import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.utils import timezone

from .fields import PostgreSQLEnumField


def handover_photo_upload_path(instance, _filename: str) -> str:
    """Return an opaque, protocol-scoped storage name for a checklist photo."""
    checklist_item = instance.raum_merkmal
    protocol_id = checklist_item.raumprotokoll.protokoll_id
    return f"u/{protocol_id.hex}/{checklist_item.pk.hex}/{uuid.uuid4().hex}"


def _application_proof_upload_path(instance, category: str) -> str:
    return f"bewerbungen/{instance.pk.hex}/{category}/{uuid.uuid4().hex}"


def income_proof_upload_path(instance, _filename: str) -> str:
    return _application_proof_upload_path(instance, "einkommen")


def identity_proof_upload_path(instance, _filename: str) -> str:
    return _application_proof_upload_path(instance, "identitaet")


def credit_report_proof_upload_path(instance, _filename: str) -> str:
    return _application_proof_upload_path(instance, "bonitaet")


def application_proof_upload_path(instance, _filename: str) -> str:
    category_directories = {
        ApplicationProofCategory.INCOME: "einkommen",
        ApplicationProofCategory.IDENTITY: "identitaet",
        ApplicationProofCategory.CREDIT_REPORT: "bonitaet",
    }
    return _application_proof_upload_path(
        instance.application,
        category_directories[instance.category],
    )


def calculate_photo_checksum(photo) -> str:
    """Return the SHA-256 checksum while preserving the current file position."""
    position = photo.tell()
    digest = hashlib.sha256()
    try:
        photo.seek(0)
        for chunk in photo.chunks():
            digest.update(chunk)
    finally:
        photo.seek(position)
    return digest.hexdigest()


class Geschlecht(models.TextChoices):
    MALE = "male", "male"
    FEMALE = "female", "female"
    DIVERS = "divers", "divers"


class WohnungStatus(models.TextChoices):
    TAKEN = "taken", "taken"
    FREE = "free", "free"
    BLOCKED = "blocked", "blocked"


class BewerbungStatus(models.TextChoices):
    OPEN = "open", "open"
    DECLINED = "declined", "declined"
    BLOCKED = "blocked", "blocked"


class ApplicationProofCategory(models.TextChoices):
    INCOME = "income", "Gehaltsnachweise"
    IDENTITY = "identity", "Identitätsnachweis"
    CREDIT_REPORT = "credit_report", "SCHUFA-Unterlage"


class StellplatzTyp(models.TextChoices):
    CAR = "car", "car"
    EV = "ev", "ev"
    BIKE = "bike", "bike"
    EBIKE = "ebike", "ebike"


class SchluesselStatus(models.TextChoices):
    LOST = "lost", "lost"
    IN_USE = "in_use", "in_use"
    BLOCKED = "blocked", "blocked"


class ProtokollTyp(models.TextChoices):
    MOVE_IN = "move_in", "move_in"
    MOVE_OUT = "move_out", "move_out"


class ProtokollStatus(models.TextChoices):
    OPEN = "open", "open"
    SIGNED = "signed", "signed"
    BLOCKED = "blocked", "blocked"


class MerkmalDatentyp(models.TextChoices):
    REIBEPUTZ = "Reibeputz", "Reibeputz"
    GEKALKT = "gekalkt", "gekalkt"
    OHNE_TAPETE = "ohne Tapete", "ohne Tapete"
    TAPEZIERFAEHIG = "tapezierfähig", "tapezierfähig"
    RAUFASER = "Raufaser", "Raufaser"
    TEXTILTAPETE = "Textiltapete", "Textiltapete"
    GEMUSTERTE_TAPETE = "gemusterte Tapete", "gemusterte Tapete"
    HOLZVERKLEIDUNG = "Holzverkleidung", "Holzverkleidung"
    GESTRICHEN = "gestrichen", "gestrichen"
    FLIESEN = "Fliesen", "Fliesen"
    STEIN = "Stein", "Stein"
    ORDENTLICH = "ordentlich", "ordentlich"
    UNSAUBER = "unsauber", "unsauber"
    NEU = "neu", "neu"
    NEUWERTIG = "neuwertig", "neuwertig"
    GEBRAUCHSSPUREN = "Gebrauchsspuren", "Gebrauchsspuren"
    SEHR_ABGENUTZT = "sehr abgenutzt", "sehr abgenutzt"
    GLATT_ZUGEGIPST = "glatt zugegipst", "glatt zugegipst"
    UNSAUBER_ZUGEGIPST = "unsauber zugegipst", "unsauber zugegipst"
    NICHT_ZUGEGIPST = "nicht zugegipst", "nicht zugegipst"
    TEPPICHBODEN = "Teppichboden", "Teppichboden"
    LAMINAT = "Laminat", "Laminat"
    PARKETT = "Parkett", "Parkett"
    PVC = "PVC", "PVC"
    KORK = "Kork", "Kork"
    ESTRICH_KEIN_BODEN = "Estrich / kein Boden", "Estrich / kein Boden"
    SAUBER = "sauber", "sauber"
    NICHT_SAUBER = "nicht sauber", "nicht sauber"
    OK = "OK", "OK"
    NICHT_OK = "nicht OK", "nicht OK"
    NICHT_TESTBAR = "nicht testbar", "nicht testbar"
    LAUT_MIETER_OK = "laut Mieter OK", "laut Mieter OK"
    VERFAERBUNGEN = "Verfärbungen", "Verfärbungen"
    BESENREIN = "besenrein", "besenrein"
    SAUBER_GEREINIGT = "sauber gereinigt", "sauber gereinigt"
    NICHT_BESENREIN = "nicht besenrein", "nicht besenrein"


class UebergabeStatus(models.TextChoices):
    RENOVATED = "renovated", "renovated"
    UNRENOVATED = "unrenovated", "unrenovated"


class AbnahmeStatus(models.TextChoices):
    ACCEPTED = "accepted", "accepted"
    ACCEPTED_WITH_RESERVATION = "accepted_with_reservation", "accepted_with_reservation"
    NOT_FULLY_ACCEPTED = "not_fully_accepted", "not_fully_accepted"


class Person(models.Model):
    person_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="person_profile",
        blank=True,
        null=True,
    )
    is_employee = models.BooleanField(default=False)
    wohnung = models.ForeignKey(
        "Wohnung",
        on_delete=models.SET_NULL,
        related_name="personen",
        blank=True,
        null=True,
    )
    vorname = models.CharField(max_length=255)
    nachname = models.CharField(max_length=255)
    titel = models.CharField(max_length=255, blank=True, default="")
    geschlecht = PostgreSQLEnumField(
        enum_type="geschlecht_enum",
        choices=Geschlecht.choices,
        max_length=255,
        blank=True,
        null=True,
    )
    email = models.EmailField(max_length=255, unique=True)
    telefonnummer = models.CharField(max_length=255, blank=True, default="")
    geburtsdatum = models.DateField(blank=True, null=True)
    salutation = models.CharField(
        max_length=10,
        blank=True,
        default="",
        choices=[("mr", "Herr"), ("ms", "Frau"), ("neutral", "Keine Anrede")],
    )
    street_address = models.CharField(max_length=255, blank=True, default="")
    postal_code = models.CharField(max_length=20, blank=True, default="")
    city = models.CharField(max_length=255, blank=True, default="")
    country = models.CharField(max_length=100, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "person"
        permissions = [
            ("access_applicant_area", "Kann auf den Bewerberbereich zugreifen"),
            ("access_tenant_area", "Kann auf den vorbereiteten Mieterbereich zugreifen"),
            ("access_employee_area", "Kann auf den Mitarbeiterbereich zugreifen"),
            ("manage_user_accounts", "Kann Konten und Zugriffsrechte verwalten"),
        ]

    def __str__(self) -> str:
        return f"{self.vorname} {self.nachname}"


class AccountEmailChangeThrottle(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    last_sent_at = models.DateTimeField()


class PendingEmailChange(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    new_email = models.EmailField(max_length=150)
    credentials_hash = models.CharField(max_length=64)
    challenge = models.UUIDField(default=uuid.uuid4)
    code_hash = models.CharField(max_length=128)
    expires_at = models.DateTimeField()
    last_sent_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)

    def issue_code(self):
        code = "000000" if settings.DEMO_MODE else f"{secrets.randbelow(10**6):06d}"
        while not settings.DEMO_MODE and self.code_hash and check_password(code, self.code_hash):
            code = f"{secrets.randbelow(10**6):06d}"
        self.code_hash = make_password(code)
        self.challenge = uuid.uuid4()
        self.last_sent_at = timezone.now()
        self.expires_at = self.last_sent_at + timedelta(minutes=15)
        self.attempts = 0
        return code


class RegistrationVerification(models.Model):
    CODE_LENGTH = 6
    CODE_VALIDITY = timedelta(minutes=15)
    MAX_ATTEMPTS = 5
    RESEND_DELAY = timedelta(minutes=1)

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="registration_verification",
    )
    code_hash = models.CharField(max_length=128)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    last_sent_at = models.DateTimeField()

    class Meta:
        db_table = "registration_verification"

    def issue_code(self) -> str:
        code = (
            "000000"
            if settings.DEMO_MODE
            else f"{secrets.randbelow(10**self.CODE_LENGTH):0{self.CODE_LENGTH}d}"
        )
        while not settings.DEMO_MODE and self.code_hash and check_password(code, self.code_hash):
            code = f"{secrets.randbelow(10**self.CODE_LENGTH):0{self.CODE_LENGTH}d}"
        now = timezone.now()
        self.code_hash = make_password(code)
        self.expires_at = now + self.CODE_VALIDITY
        self.attempts = 0
        self.last_sent_at = now
        return code

    def matches(self, code: str) -> bool:
        return (
            self.attempts < self.MAX_ATTEMPTS
            and self.expires_at >= timezone.now()
            and check_password(code, self.code_hash)
        )

    def can_resend(self) -> bool:
        return self.last_sent_at + self.RESEND_DELAY <= timezone.now()


class EmployeeLoginVerification(models.Model):
    CODE_LENGTH = 6
    CODE_VALIDITY = timedelta(minutes=15)
    MAX_ATTEMPTS = 5

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="employee_login_verification",
    )
    code_hash = models.CharField(max_length=128)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table = "employee_login_verification"

    def issue_code(self) -> str:
        code = (
            "000000"
            if settings.DEMO_MODE
            else f"{secrets.randbelow(10**self.CODE_LENGTH):0{self.CODE_LENGTH}d}"
        )
        while not settings.DEMO_MODE and self.code_hash and check_password(code, self.code_hash):
            code = f"{secrets.randbelow(10**self.CODE_LENGTH):0{self.CODE_LENGTH}d}"
        self.code_hash = make_password(code)
        self.expires_at = timezone.now() + self.CODE_VALIDITY
        self.attempts = 0
        return code

    def matches(self, code: str) -> bool:
        return (
            self.attempts < self.MAX_ATTEMPTS
            and self.expires_at >= timezone.now()
            and check_password(code, self.code_hash)
        )


class AccountLoginThrottle(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="login_throttle",
    )
    failed_attempts = models.PositiveSmallIntegerField(default=0)
    locked_until = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "account_login_throttle"


class LoginIpThrottle(models.Model):
    ip_fingerprint = models.CharField(max_length=64, unique=True)
    failed_attempts = models.PositiveSmallIntegerField(default=0)
    window_started_at = models.DateTimeField()
    locked_until = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "login_ip_throttle"


class WohnungQuerySet(models.QuerySet):
    def available(self) -> "WohnungQuerySet":
        return self.filter(status=WohnungStatus.FREE)


class Wohnung(models.Model):
    objects = WohnungQuerySet.as_manager()

    @property
    def display_number(self) -> str:
        """Keep the original identifier while matching the public floor numbering."""
        if self.etage == 0 and self.wohnungsnummer in {"1", "2", "3", "4", "5"}:
            return self.wohnungsnummer.zfill(3)
        return self.wohnungsnummer

    wohnung_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    etage = models.SmallIntegerField(default=0)
    wohnungsnummer = models.CharField(max_length=255)
    gebaeudenummer = models.CharField(max_length=255)
    groesse_qm = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    zimmeranzahl = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    kaltmiete = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    warmmiete = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    kaution = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    barrierefrei = models.BooleanField(default=False)
    description = models.TextField(blank=True, default="", max_length=5000)
    equipment = models.TextField(blank=True, default="", max_length=3000)
    heating_type = models.CharField(max_length=120, blank=True, default="")
    energy_information = models.TextField(blank=True, default="", max_length=3000)
    planned_move_in = models.CharField(max_length=120, blank=True, default="")
    max_occupants = models.PositiveSmallIntegerField(blank=True, null=True)
    occupancy_requirement_reason = models.TextField(blank=True, default="")
    pet_review_required = models.BooleanField(blank=True, null=True)
    pet_review_reason = models.TextField(blank=True, default="")
    requirements_version = models.PositiveIntegerField(default=1, editable=False)
    status = PostgreSQLEnumField(
        enum_type="wohnung_status_enum",
        choices=WohnungStatus.choices,
        default=WohnungStatus.FREE,
        max_length=255,
    )
    zaehlernummer_wasser_kalt = models.CharField(max_length=255, blank=True, default="")
    zaehlernummer_wasser_warm = models.CharField(max_length=255, blank=True, default="")
    zaehlernummer_heizung = models.CharField(max_length=255, blank=True, default="")
    zaehlernummer_strom = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "wohnung"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(groesse_qm__gte=0), name="wohnung_groesse_nicht_negativ"
            ),
            models.CheckConstraint(
                condition=models.Q(zimmeranzahl__gte=0), name="wohnung_zimmer_nicht_negativ"
            ),
            models.CheckConstraint(
                condition=models.Q(kaltmiete__gte=0), name="wohnung_kaltmiete_nicht_negativ"
            ),
            models.CheckConstraint(
                condition=models.Q(warmmiete__gte=0), name="wohnung_warmmiete_nicht_negativ"
            ),
            models.CheckConstraint(
                condition=models.Q(kaution__gte=0), name="wohnung_kaution_nicht_negativ"
            ),
        ]

    def __str__(self) -> str:
        return f"Gebäude {self.gebaeudenummer}, Wohnung {self.display_number}"

    def occupancy_decline_reason(self, people_count: int) -> str:
        return (
            f"Haushalt mit {people_count} Personen überschreitet die Höchstzahl von "
            f"{self.max_occupants} Personen. Wohnungsanforderung: "
            f"{self.occupancy_requirement_reason}"
        ).strip()

    def save(self, *args, notification_origin="", **kwargs):
        requirement_fields = (
            "max_occupants",
            "occupancy_requirement_reason",
            "pet_review_required",
            "pet_review_reason",
        )
        if self._state.adding:
            return super().save(*args, **kwargs)

        with transaction.atomic():
            previous = (
                type(self)
                .objects.select_for_update()
                .filter(pk=self.pk)
                .values(*requirement_fields, "requirements_version")
                .first()
            )
            update_fields = kwargs.get("update_fields")
            fields_to_check = (
                set(requirement_fields)
                if update_fields is None
                else set(requirement_fields) & set(update_fields)
            )
            requirements_changed = previous and any(
                getattr(self, field) != previous[field] for field in fields_to_check
            )
            occupancy_limit_changed = (
                previous
                and "max_occupants" in fields_to_check
                and self.max_occupants != previous["max_occupants"]
            )
            if previous:
                self.requirements_version = previous["requirements_version"]
            if requirements_changed:
                self.requirements_version += 1
                if update_fields is not None:
                    kwargs["update_fields"] = {*update_fields, "requirements_version"}
            saved = super().save(*args, **kwargs)
            if occupancy_limit_changed and self.max_occupants is not None:
                now = timezone.now()
                application_ids = (
                    Bewerbung.objects.filter(
                        wohnung_id=self.pk,
                        status=BewerbungStatus.OPEN,
                        interest_withdrawn_at__isnull=True,
                        main_application_unlocked=False,
                        submitted_at__isnull=True,
                        personenanzahl__gt=self.max_occupants,
                    )
                    .order_by("pk")
                    .values_list("pk", flat=True)
                )
                from .notification_locks import lock_application_notifications

                for application_id in application_ids:
                    lock_application_notifications(application_id)
                applications = list(
                    Bewerbung.objects.select_for_update()
                    .filter(
                        wohnung_id=self.pk,
                        status=BewerbungStatus.OPEN,
                        interest_withdrawn_at__isnull=True,
                        main_application_unlocked=False,
                        submitted_at__isnull=True,
                        personenanzahl__gt=self.max_occupants,
                    )
                    .values_list("pk", "personenanzahl")
                )
                for application_id, people_count in applications:
                    Bewerbung.objects.filter(pk=application_id).update(
                        status=BewerbungStatus.DECLINED,
                        updated_at=now,
                    )
                    rejection = ApplicationReviewEvent.objects.create(
                        application_id=application_id,
                        kind=ApplicationReviewEvent.Kind.OCCUPANCY_DECLINED,
                        to_value=BewerbungStatus.DECLINED,
                        reason=self.occupancy_decline_reason(people_count),
                        requirements_version=self.requirements_version,
                    )
                    from .decision_notifications import queue_decision_notification
                    from .viewings import cancel_open_viewings

                    queue_decision_notification(
                        "application_rejected",
                        application_id,
                        rejection.pk,
                        rejection.application.person.user_id,
                        origin=notification_origin,
                    )

                    cancel_open_viewings(
                        application_id,
                        reason="Bewerbung wegen Personenhöchstzahl beendet",
                        notify=True,
                    )
            return saved


def apartment_photo_upload_path(instance, _filename):
    return f"apartments/{instance.apartment_id}/{uuid.uuid4().hex}.jpg"


class ApartmentPhoto(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    apartment = models.ForeignKey(Wohnung, on_delete=models.CASCADE, related_name="photos")
    image = models.ImageField(upload_to=apartment_photo_upload_path)
    caption = models.CharField(max_length=160, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at", "pk")


class Bewerbung(models.Model):
    class Priority(models.IntegerChoices):
        UNRATED = 0, "Unbewertet"
        LOW = 1, "Niedrig"
        NORMAL = 2, "Normal"
        HIGH = 3, "Hoch"

    bewerbung_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    person = models.ForeignKey(Person, on_delete=models.CASCADE, related_name="bewerbungen")
    wohnung = models.ForeignKey(Wohnung, on_delete=models.CASCADE, related_name="bewerbungen")
    score = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    review_priority = models.PositiveSmallIntegerField(
        choices=Priority.choices,
        default=Priority.UNRATED,
    )
    review_priority_reason = models.TextField(blank=True, default="")
    personenanzahl = models.PositiveSmallIntegerField(default=1, validators=[MinValueValidator(1)])
    ueber_mich = models.TextField()
    haustiere = models.BooleanField(default=False)
    barrierefreiheit_benoetigt = models.BooleanField(default=False)
    alternative_wohnung_akzeptiert = models.BooleanField(default=False)
    status = PostgreSQLEnumField(
        enum_type="bewerbung_status_enum",
        choices=BewerbungStatus.choices,
        default=BewerbungStatus.OPEN,
        max_length=255,
    )
    main_application_unlocked = models.BooleanField(
        default=False,
        help_text=(
            "Wird durch die Mitarbeiterseite nach Besichtigung und positiver Eignungsentscheidung "
            "gesetzt."
        ),
    )
    interest_withdrawn_at = models.DateTimeField(blank=True, null=True, editable=False)
    assigned_on_acceptance = models.BooleanField(default=False, editable=False)
    income_proof = models.FileField(upload_to=income_proof_upload_path, blank=True)
    income_proof_original_name = models.CharField(max_length=255, blank=True, default="")
    identity_proof = models.FileField(upload_to=identity_proof_upload_path, blank=True)
    identity_proof_original_name = models.CharField(max_length=255, blank=True, default="")
    credit_report_proof = models.FileField(
        upload_to=credit_report_proof_upload_path,
        blank=True,
    )
    credit_report_proof_original_name = models.CharField(max_length=255, blank=True, default="")
    submitted_at = models.DateTimeField(blank=True, null=True, editable=False)
    accepted_at = models.DateTimeField(blank=True, null=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "bewerbung"
        constraints = [
            models.UniqueConstraint(
                condition=models.Q(
                    status=BewerbungStatus.OPEN,
                    interest_withdrawn_at__isnull=True,
                ),
                fields=("person",),
                name="bewerbung_eine_offene_pro_person",
            ),
            models.CheckConstraint(
                condition=models.Q(personenanzahl__gte=1),
                name="bewerbung_personenanzahl_mindestens_eins",
            ),
            models.CheckConstraint(
                condition=models.Q(score__gte=0), name="bewerbung_score_nicht_negativ"
            ),
        ]

    @property
    def acceptance_eligible(self) -> bool:
        return (
            self.status == BewerbungStatus.OPEN
            and self.submitted_at is not None
            and self.interest_withdrawn_at is None
        )

    @property
    def main_application_accessible(self) -> bool:
        return (
            self.main_application_unlocked
            and self.status == BewerbungStatus.OPEN
            and self.interest_withdrawn_at is None
        )

    @property
    def suitability_review_flags(self) -> tuple[str, ...]:
        flags = []
        if self.wohnung.pet_review_required is True and self.haustiere:
            flags.append("Tierhaltung muss geprüft werden")
        return tuple(flags)

    def get_applicant_status_display(self) -> str:
        if self.interest_withdrawn_at is not None:
            return "Zurückgezogen"
        if self.status == BewerbungStatus.DECLINED:
            return "Abgelehnt"
        if self.status == BewerbungStatus.BLOCKED:
            return "Gesperrt"
        if self.accepted_at is not None and self.acceptance_eligible:
            return "Als Mieter angenommen"
        if self.submitted_at is not None:
            return "Hauptbewerbung eingereicht"
        if self.main_application_unlocked:
            return "Hauptbewerbung freigeschaltet"
        return "In Bearbeitung"

    def get_latest_viewing_status_display(self):
        return dict(ViewingAppointment.Status.choices).get(
            getattr(self, "latest_viewing_status", None), "Ohne Termin"
        )

    @property
    def contract_progress(self):
        kinds = {event.kind for event in self.review_events.all()}
        if ApplicationReviewEvent.Kind.CONTRACT_RETURN_RECORDED in kinds:
            return ApplicationReviewEvent.Kind.CONTRACT_RETURN_RECORDED
        if ApplicationReviewEvent.Kind.CONTRACT_SENT in kinds:
            return ApplicationReviewEvent.Kind.CONTRACT_SENT
        return None

    def get_applicant_next_step(self) -> str:
        if self.interest_withdrawn_at is not None:
            return "Für diese Bewerbung sind keine weiteren Schritte möglich."
        if self.status == BewerbungStatus.DECLINED:
            return "Die Bewerbung wurde beendet."
        if self.status == BewerbungStatus.BLOCKED:
            return "Die Bewerbung ist derzeit gesperrt."
        if hasattr(self, "rental"):
            return "Die Vermietung ist abgeschlossen. Ihre Vertragsunterlagen finden Sie im Konto."
        if self.accepted_at is not None and self.acceptance_eligible:
            progress = self.contract_progress
            if progress == ApplicationReviewEvent.Kind.CONTRACT_RETURN_RECORDED:
                return "Ihr Vertrag ist eingegangen. Die Verwaltung schließt die Vermietung ab."
            if progress == ApplicationReviewEvent.Kind.CONTRACT_SENT:
                return (
                    "Bitte prüfen und unterschreiben Sie den Mietvertrag. "
                    "Laden Sie ihn anschließend als PDF in Ihrer Hauptbewerbung hoch."
                )
            return "Die Verwaltung bereitet den Mietvertrag vor. Bitte warten Sie auf die E-Mail."
        if self.submitted_at is not None:
            return (
                "Bitte warten Sie auf die Rückmeldung des Mitarbeiters. "
                "Die Verwaltung prüft die Hauptbewerbung; "
                "aktuell ist keine weitere Aktion erforderlich."
            )
        if self.main_application_unlocked:
            return "Bitte reichen Sie die Hauptbewerbung mit allen drei Nachweisen ein."
        appointment = self.viewings.first()
        if appointment:
            if appointment.status == "planned" and appointment.can_respond:
                return "Sie sind am Zug: Bitte sagen Sie den Besichtigungstermin zu oder ab."
            if appointment.status == "confirmed" and appointment.starts_at > timezone.now():
                return "Der Termin ist bestätigt. Die Verwaltung berücksichtigt Ihre Zusage."
            if appointment.status in ("applicant_declined", "cancelled"):
                return (
                    "Ihre Bewerbung bleibt aktiv. Die Verwaltung prüft die weitere Terminplanung."
                )
            return (
                "Die Verwaltung prüft das Besichtigungsergebnis "
                "und die Freischaltung der Hauptbewerbung."
            )
        return (
            "Warten Sie auf die nächste Rückmeldung zu Ihrer Bewerbung. "
            "Die Verwaltung prüft; aktuell ist keine weitere Aktion erforderlich."
        )

    def get_next_actor_display(self):
        if (
            self.interest_withdrawn_at
            or self.status != BewerbungStatus.OPEN
            or hasattr(self, "rental")
        ):
            return "Abgeschlossen / keine offene Aktion"
        if self.accepted_at is not None and self.acceptance_eligible:
            if self.contract_progress == ApplicationReviewEvent.Kind.CONTRACT_SENT:
                return "Bewerber"
            return "Verwaltung"
        if self.submitted_at is not None:
            return "Verwaltung"
        if self.submitted_at is None and self.main_application_unlocked:
            return "Bewerber"
        appointment = self.viewings.first()
        if appointment and appointment.status == "planned" and appointment.can_respond:
            return "Bewerber"
        return "Verwaltung"

    def get_employee_next_step(self):
        if self.accepted_at and self.acceptance_eligible and not hasattr(self, "rental"):
            progress = self.contract_progress
            if progress == ApplicationReviewEvent.Kind.CONTRACT_RETURN_RECORDED:
                return "Prüfen Sie den zurückgesandten Vertrag und schließen Sie die Vermietung ab."
            if progress == ApplicationReviewEvent.Kind.CONTRACT_SENT:
                return "Warten Sie auf den unterschriebenen Vertrag und erfassen Sie den Rücklauf."
            return "Bereiten Sie den Mietvertrag vor und senden Sie ihn an den Bewerber."
        if self.accepted_at or self.interest_withdrawn_at or self.status != BewerbungStatus.OPEN:
            return self.get_applicant_next_step()
        from .dashboard import STEP_LABELS, application_rows

        step = (
            application_rows(timezone.now())
            .filter(pk=self.pk)
            .values_list("dashboard_step", flat=True)
            .first()
        )
        return STEP_LABELS[step] if step else self.get_applicant_next_step()


class RentalQuerySet(models.QuerySet):
    def for_tenant(self, account):
        return self.filter(tenant=account, application__person__user=account)


class Rental(models.Model):
    application = models.OneToOneField(Bewerbung, on_delete=models.PROTECT, related_name="rental")
    wohnung = models.OneToOneField(Wohnung, on_delete=models.PROTECT, related_name="rental")
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="rentals"
    )
    completed_at = models.DateTimeField(auto_now_add=True)
    contract_pdf = models.BinaryField()

    objects = RentalQuerySet.as_manager()


class ReturnedRentalContract(models.Model):
    application = models.OneToOneField(
        Bewerbung, on_delete=models.CASCADE, related_name="returned_contract"
    )
    pdf = models.BinaryField()


class ApplicationReviewEvent(models.Model):
    class Kind(models.TextChoices):
        PRIORITY_CHANGED = "priority_changed", "Priorität geändert"
        ELIGIBILITY_APPROVED = "eligibility_approved", "Einzelfall freigegeben"
        UNIT_RENTED_DECLINED = "unit_rented_declined", "Wohnung anderweitig vermietet"
        OCCUPANCY_DECLINED = "occupancy_declined", "Wegen Belegungsgrenze abgelehnt"
        MAIN_UNLOCKED = "main_unlocked", "Main-Bewerbung freigeschaltet"
        INVITATION_SENT = "invitation_sent", "Einladung per E-Mail versendet"
        INVITATION_SUPPRESSED = "invitation_suppressed", "Einladungsversand unterdrückt"
        INVITATION_FAILED = "invitation_failed", "Einladungsversand fehlgeschlagen"
        ACCEPTED = "accepted", "Bewerbung angenommen"
        CONTRACT_SENT = "contract_sent", "Mietvertrag zum Versand übergeben"
        CONTRACT_RETURN_RECORDED = "contract_return_recorded", "Vertragsrücklauf erfasst"
        CONTRACT_FAILED = "contract_failed", "Mietvertragsversand fehlgeschlagen"

    review_event_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(
        Bewerbung,
        on_delete=models.CASCADE,
        related_name="review_events",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="application_review_events",
    )
    kind = models.CharField(max_length=32, choices=Kind.choices)
    from_value = models.CharField(max_length=32, blank=True, default="")
    to_value = models.CharField(max_length=32, blank=True, default="")
    reason = models.TextField(blank=True, default="")
    requirements_version = models.PositiveIntegerField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def get_priority_change_display(self) -> str:
        labels = {str(value): label for value, label in Bewerbung.Priority.choices}
        previous = labels.get(self.from_value, "Unbekannt")
        current = labels.get(self.to_value, "Unbekannt")
        return f"{previous} → {current}"

    class Meta:
        db_table = "application_review_event"
        ordering = ("-created_at", "-review_event_id")
        indexes = [
            models.Index(
                fields=("application", "kind", "requirements_version"),
                name="review_app_kind_version_idx",
            ),
        ]


class ViewingAppointment(models.Model):
    class Status(models.TextChoices):
        PLANNED = "planned", "Geplant"
        CONFIRMED = "confirmed", "Bestätigt"
        COMPLETED = "completed", "Durchgeführt"
        APPLICANT_DECLINED = "applicant_declined", "Vom Bewerber abgesagt"
        CANCELLED = "cancelled", "Abgesagt"
        NO_SHOW = "no_show", "Nicht erschienen"

    appointment_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(Bewerbung, on_delete=models.CASCADE, related_name="viewings")
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    proposed_start = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.PLANNED)
    version = models.PositiveIntegerField(default=1, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def is_open(self):
        return self.status in (self.Status.PLANNED, self.Status.CONFIRMED)

    @property
    def can_respond(self):
        return self.is_open and self.starts_at > timezone.now()

    @property
    def can_record_result(self):
        return self.is_open and self.ends_at <= timezone.now()

    @property
    def can_propose(self):
        return (
            self.status == self.Status.APPLICANT_DECLINED
            and self.application.status == BewerbungStatus.OPEN
            and self.application.interest_withdrawn_at is None
            and self.application.viewings.first().pk == self.pk
            and self.application.viewings.filter(status=self.Status.APPLICANT_DECLINED).count() >= 3
            and not self.application.viewings.filter(status__in=("planned", "confirmed")).exists()
        )

    def snapshot(self):
        return {
            "starts_at": self.starts_at.isoformat(),
            "ends_at": self.ends_at.isoformat(),
            "status": self.status,
            "proposed_start": self.proposed_start.isoformat() if self.proposed_start else None,
        }

    class Meta:
        db_table = "viewing_appointment"
        ordering = ("-created_at", "-appointment_id")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(ends_at__gt=models.F("starts_at")),
                name="viewing_end_after_start",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=(
                        "planned",
                        "confirmed",
                        "completed",
                        "applicant_declined",
                        "cancelled",
                        "no_show",
                    )
                ),
                name="viewing_valid_status",
            ),
            models.UniqueConstraint(
                fields=("application",),
                condition=models.Q(status__in=("planned", "confirmed")),
                name="viewing_one_open_per_app",
            ),
        ]


class ViewingAppointmentEvent(models.Model):
    class Kind(models.TextChoices):
        CREATED = "created", "Besichtigung geplant"
        RESCHEDULED = "rescheduled", "Besichtigung verschoben"
        STATUS_CHANGED = "status_changed", "Terminstatus geändert"
        RECORDED = "recorded", "Besichtigung nachgetragen"
        MAIL_SENT = "mail_sent", "Terminbenachrichtigung versendet"
        MAIL_FAILED = "mail_failed", "Terminversand fehlgeschlagen"
        PROPOSAL_CHANGED = "proposal_changed", "Alternativtermin vorgeschlagen / geändert"

    class NotificationStatus(models.TextChoices):
        SUPPRESSED = "suppressed", "Durch Einstellungen oder fehlenden Zugang unterdrückt"
        NONE = "none", "Keine Benachrichtigung erforderlich"
        PENDING = "pending", "Versand ausstehend"
        SENT = "sent", "Versendet"
        FAILED = "failed", "Versand fehlgeschlagen"
        SENDING = "sending", "Versand reserviert"
        UNCERTAIN = "uncertain", "Versandergebnis unklar"
        OBSOLETE = "obsolete", "Überholt"

    event_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    appointment = models.ForeignKey(
        ViewingAppointment, on_delete=models.CASCADE, related_name="events"
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="viewing_events",
    )
    kind = models.CharField(max_length=24, choices=Kind.choices)
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)
    reason = models.TextField(blank=True, default="")
    appointment_version = models.PositiveIntegerField()
    notification_status = models.CharField(
        max_length=16, choices=NotificationStatus.choices, default=NotificationStatus.NONE
    )
    notification_url = models.URLField(max_length=2048, blank=True, default="")
    recipient_results = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def before_status_display(self):
        return dict(ViewingAppointment.Status.choices).get(self.before.get("status"), "—")

    @property
    def after_status_display(self):
        return dict(ViewingAppointment.Status.choices).get(self.after.get("status"), "—")

    @property
    def before_start(self):
        from django.utils.dateparse import parse_datetime

        value = self.before.get("starts_at")
        return parse_datetime(value) if value else None

    @property
    def after_start(self):
        from django.utils.dateparse import parse_datetime

        value = self.after.get("starts_at")
        return parse_datetime(value) if value else None

    @property
    def before_end(self):
        from django.utils.dateparse import parse_datetime

        value = self.before.get("ends_at")
        return parse_datetime(value) if value else None

    @property
    def after_end(self):
        from django.utils.dateparse import parse_datetime

        value = self.after.get("ends_at")
        return parse_datetime(value) if value else None

    @property
    def before_proposed_start(self):
        from django.utils.dateparse import parse_datetime

        value = self.before.get("proposed_start")
        return parse_datetime(value) if value else None

    @property
    def after_proposed_start(self):
        from django.utils.dateparse import parse_datetime

        value = self.after.get("proposed_start")
        return parse_datetime(value) if value else None

    class Meta:
        db_table = "viewing_appointment_event"
        ordering = ("-created_at", "-event_id")


class ApplicationProof(models.Model):
    proof_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(
        Bewerbung,
        on_delete=models.CASCADE,
        related_name="proof_files",
    )
    category = models.CharField(max_length=32, choices=ApplicationProofCategory.choices)
    file = models.FileField(upload_to=application_proof_upload_path)
    original_name = models.CharField(max_length=255)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "application_proof"
        ordering = ("uploaded_at", "proof_id")
        indexes = [
            models.Index(fields=("application", "category"), name="app_proof_category_idx"),
        ]


class ApplicationProofCleanup(models.Model):
    cleanup_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    storage_name = models.CharField(max_length=512, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "application_proof_cleanup"
        ordering = ("created_at", "cleanup_id")


class Stellplatz(models.Model):
    stellplatz_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    stellplatz_typ = PostgreSQLEnumField(
        enum_type="stellplatz_typ_enum",
        choices=StellplatzTyp.choices,
        max_length=255,
    )
    miete = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "stellplatz"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(miete__gte=0), name="stellplatz_miete_nicht_negativ"
            ),
        ]

    def __str__(self) -> str:
        return self.name


class StellplatzZuordnung(models.Model):
    stellplatz_zuordnung_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    stellplatz = models.ForeignKey(Stellplatz, on_delete=models.CASCADE, related_name="zuordnungen")
    wohnung = models.ForeignKey(
        Wohnung, on_delete=models.CASCADE, related_name="stellplatz_zuordnungen"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "stellplatz_zuordnung"
        constraints = [
            models.UniqueConstraint(fields=("stellplatz",), name="stellplatz_nur_einer_wohnung"),
        ]


class BewerbungStellplatz(models.Model):
    pk = models.CompositePrimaryKey("bewerbung_id", "stellplatz_id")
    bewerbung = models.ForeignKey(
        Bewerbung, on_delete=models.CASCADE, related_name="bewerbung_stellplaetze"
    )
    stellplatz = models.ForeignKey(
        Stellplatz, on_delete=models.CASCADE, related_name="bewerbung_stellplaetze"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "bewerbung_stellplatz"


class Schluessel(models.Model):
    schluessel_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    wohnung = models.ForeignKey(Wohnung, on_delete=models.CASCADE, related_name="schluessel")
    bezeichnung = models.CharField(max_length=255)
    anzahl = models.PositiveSmallIntegerField(default=0)
    aufschrift = models.CharField(max_length=255, blank=True, default="")
    status = PostgreSQLEnumField(
        enum_type="schluessel_status_enum",
        choices=SchluesselStatus.choices,
        max_length=255,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "schluessel"


class Protokoll(models.Model):
    protokoll_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    wohnung = models.ForeignKey(Wohnung, on_delete=models.CASCADE, related_name="protokolle")
    person = models.ForeignKey(Person, on_delete=models.CASCADE, related_name="protokolle")
    uebergabe_zeitpunkt = models.DateTimeField(default=timezone.now)
    vermieter_name = models.CharField(max_length=255, default="")
    mieter_zukuenftige_anschrift = models.TextField(blank=True, default="")
    protokoll_typ = PostgreSQLEnumField(
        enum_type="protokoll_typ_enum",
        choices=ProtokollTyp.choices,
        max_length=255,
    )
    status = PostgreSQLEnumField(
        enum_type="protokoll_status_enum",
        choices=ProtokollStatus.choices,
        default=ProtokollStatus.OPEN,
        max_length=255,
    )
    uebergabe_status = PostgreSQLEnumField(
        enum_type="uebergabe_status_enum",
        choices=UebergabeStatus.choices,
        max_length=255,
    )
    abnahme_status = PostgreSQLEnumField(
        enum_type="abnahme_status_enum",
        choices=AbnahmeStatus.choices,
        max_length=255,
    )
    zaehlerstand_wasser_kalt = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    zaehlerstand_wasser_warm = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    zaehlerstand_heizung = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    zaehlerstand_strom = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    zaehlernummer_wasser_kalt = models.CharField(max_length=255, default="")
    zaehlernummer_wasser_warm = models.CharField(max_length=255, default="")
    zaehlernummer_heizung = models.CharField(max_length=255, default="")
    zaehlernummer_strom = models.CharField(max_length=255, default="")
    heizungsablesungen = models.TextField(default="")
    anlagenblaetter_anzahl = models.PositiveSmallIntegerField(default=0)
    kaution_nachweis_vorhanden = models.BooleanField(default=False)
    erste_miete_nachweis_vorhanden = models.BooleanField(default=False)
    nachbesserung_bis = models.DateField(blank=True, null=True)
    nachbesserung_beschreibung = models.TextField(blank=True, default="")
    schluessel_ueberprueft = models.BooleanField(default=False)
    bestaetigung_erklaert = models.BooleanField(default=False)
    bestaetigt_am = models.DateTimeField(blank=True, null=True)
    dokument_pfad = models.TextField(blank=True, default="")
    dokument_hash_sha256 = models.CharField(max_length=64, blank=True, default="")
    export_snapshot = models.JSONField(default=dict, blank=True)
    gesichert_am = models.DateTimeField(null=True, blank=True)
    nachtraeglich_gesichert = models.BooleanField(default=False)
    mieter_unterschrift_fehlt_grund = models.CharField(max_length=1000, blank=True, default="")
    abgeschlossen_von = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="abgeschlossene_protokolle",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "protokoll"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(zaehlerstand_wasser_kalt__gte=0),
                name="protokoll_wasser_kalt_nicht_negativ",
            ),
            models.CheckConstraint(
                condition=models.Q(zaehlerstand_wasser_warm__gte=0),
                name="protokoll_wasser_warm_nicht_negativ",
            ),
            models.CheckConstraint(
                condition=models.Q(zaehlerstand_heizung__gte=0),
                name="protokoll_heizung_nicht_negativ",
            ),
            models.CheckConstraint(
                condition=models.Q(zaehlerstand_strom__gte=0),
                name="protokoll_strom_nicht_negativ",
            ),
        ]


class ProtokollUnterschrift(models.Model):
    protokoll = models.ForeignKey(
        Protokoll, on_delete=models.CASCADE, related_name="unterschriften"
    )
    rolle = models.CharField(
        max_length=20, choices=[("mitarbeiter", "Mitarbeiter"), ("mieter", "Mieter")]
    )
    name = models.CharField(max_length=511)
    # Storage-relative private name; no public ImageField URL is exposed.
    datei = models.TextField()
    hash_sha256 = models.CharField(max_length=64)
    erfasst_am = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("protokoll", "rolle"), name="unterschrift_pro_rolle"),
            models.CheckConstraint(
                condition=models.Q(rolle__in=["mitarbeiter", "mieter"]),
                name="unterschrift_gueltige_rolle",
            ),
        ]


class ProtokollEntwurf(models.Model):
    protokoll_entwurf_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    sitzungsschluessel = models.CharField(max_length=64)
    entwurfsbereich = models.CharField(max_length=255)
    daten = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "protokoll_entwurf"
        constraints = [
            models.UniqueConstraint(
                fields=("sitzungsschluessel", "entwurfsbereich"),
                name="protokoll_entwurf_eindeutig_pro_sitzung_und_bereich",
            )
        ]


class Raum(models.Model):
    raum_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    wohnung = models.ForeignKey(Wohnung, on_delete=models.CASCADE, related_name="raeume")
    name = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "raum"
        constraints = [
            models.UniqueConstraint(
                fields=("wohnung", "name"), name="raum_name_pro_wohnung_eindeutig"
            )
        ]

    def __str__(self) -> str:
        return self.name


class Raumprotokoll(models.Model):
    raumprotokoll_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    protokoll = models.ForeignKey(Protokoll, on_delete=models.CASCADE, related_name="raeume")
    raum = models.ForeignKey(Raum, on_delete=models.PROTECT, related_name="raumprotokolle")
    name = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "raumprotokoll"
        constraints = [
            models.UniqueConstraint(
                fields=("protokoll", "raum"), name="raumprotokoll_eindeutig_pro_protokoll"
            )
        ]


class Merkmal(models.Model):
    merkmal_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    bereich = models.CharField(max_length=255)
    bezeichnung = models.CharField(max_length=255)
    datentyp = PostgreSQLEnumField(
        enum_type="merkmal_datentyp_enum",
        choices=MerkmalDatentyp.choices,
        max_length=255,
    )
    optionen = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "merkmal"

    def __str__(self) -> str:
        return f"{self.bereich}: {self.bezeichnung}"


class RaumMerkmal(models.Model):
    raum_merkmal_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    raumprotokoll = models.ForeignKey(
        Raumprotokoll, on_delete=models.CASCADE, related_name="raum_merkmale"
    )
    merkmal = models.ForeignKey(Merkmal, on_delete=models.PROTECT, related_name="raum_merkmale")
    wert = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "raum_merkmal"
        constraints = [
            models.UniqueConstraint(
                fields=("raumprotokoll", "merkmal"),
                name="raum_merkmal_eindeutig_pro_raumprotokoll",
            )
        ]


class RaumMerkmalFoto(models.Model):
    raum_merkmal_foto_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    raum_merkmal = models.ForeignKey(
        RaumMerkmal,
        on_delete=models.CASCADE,
        related_name="fotos",
    )
    datei = models.ImageField(upload_to=handover_photo_upload_path)
    content_type = models.CharField(max_length=50)
    dateigroesse = models.PositiveIntegerField()
    inhalt_hash_sha256 = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "raum_merkmal_foto"
        constraints = [
            models.UniqueConstraint(
                fields=("raum_merkmal", "inhalt_hash_sha256"),
                condition=~models.Q(inhalt_hash_sha256=""),
                name="raum_merkmal_foto_hash_eindeutig",
            )
        ]


class HandoverPhotoCleanup(models.Model):
    cleanup_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    storage_name = models.CharField(max_length=512, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "handover_photo_cleanup"
        ordering = ("created_at", "cleanup_id")


class HandoverArchiveCleanup(models.Model):
    cleanup_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    storage_name = models.CharField(max_length=512, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "handover_archive_cleanup"
        ordering = ("created_at", "cleanup_id")


class ProtokollSchluessel(models.Model):
    protokoll_schluessel_id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )
    protokoll = models.ForeignKey(
        Protokoll, on_delete=models.CASCADE, related_name="protokoll_schluessel"
    )
    anzahl = models.PositiveSmallIntegerField()
    raum_bezeichnung = models.CharField(max_length=255)
    aufschrift = models.CharField(max_length=255, blank=True, default="")
    schluesselnummer = models.CharField(max_length=255, blank=True, default="")
    fehlt = models.BooleanField(default=False)
    fehlgrund = models.TextField(blank=True, default="")
    nachlieferung_am = models.DateField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "protokoll_schluessel"


class GlobalSettings(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    user_mail_types = models.JSONField(default=dict, blank=True)
    callback_recipients = models.JSONField(null=True)
    reply_to = models.EmailField(blank=True, default="")
    version = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(id=1), name="global_settings_singleton"),
        ]


class NotificationPreference(models.Model):
    account = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    choices = models.JSONField(default=dict, blank=True)
    version = models.PositiveBigIntegerField(default=0)
    reminders_changed_at = models.DateTimeField(null=True, blank=True, editable=False)


class GlobalSettingsChange(models.Model):
    actor_account_id = models.PositiveBigIntegerField()
    changed_at = models.DateTimeField(auto_now_add=True)
    changed_fields = models.JSONField()


class MailTestAttempt(models.Model):
    account = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, primary_key=True
    )
    next_allowed_at = models.DateTimeField()


class ProcessNotification(models.Model):
    class Kind(models.TextChoices):
        PRE_RECEIPT = "pre_receipt", "Eingang der Besichtigungsanfrage"
        PRE_TASK = "pre_task", "Neue Bewerbung prüfen"
        MAIN_RECEIPT = "main_receipt", "Eingang der Hauptbewerbung"
        MAIN_TASK = "main_task", "Hauptbewerbung prüfen"
        VIEWING_CREATED = "viewing_created", "Besichtigungseinladung"
        VIEWING_RESCHEDULED = "viewing_rescheduled", "Terminverschiebung"
        VIEWING_CANCELLED = "viewing_cancelled", "Terminabsage"
        VIEWING_RESPONSE = "viewing_response", "Terminrückmeldung"
        VIEWING_PROPOSAL = "viewing_proposal", "Alternativvorschlag"

    class Status(models.TextChoices):
        PENDING = "pending", "Versand ausstehend"
        SENDING = "sending", "Versand reserviert; Ergebnis noch offen"
        SENT = "sent", "Zum Versand übergeben"
        FAILED = "failed", "Nicht übergeben; Wiederholung möglich"
        UNCERTAIN = "uncertain", "Versandergebnis unklar; keine automatische Wiederholung"
        SUPPRESSED = "suppressed", "Durch Einstellung oder Berechtigung unterdrückt"
        OBSOLETE = "obsolete", "Überholt"

    application = models.ForeignKey(
        Bewerbung, on_delete=models.CASCADE, related_name="notifications"
    )
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    viewing_event = models.ForeignKey(
        ViewingAppointmentEvent,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="deliveries",
    )
    kind = models.CharField(max_length=32, choices=Kind.choices)
    source = models.CharField(max_length=64)
    url = models.URLField(max_length=2048)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("application", "recipient", "kind", "source"),
                name="process_notice_unique_recipient",
            )
        ]
        indexes = [models.Index(fields=("status", "created_at"), name="process_notice_pending_idx")]


class DecisionNotification(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Vorgemerkt"
        SENDING = "sending", "Versand begonnen"
        SENT = "sent", "Versendet"
        RETRY = "retry", "Wiederholung vorgemerkt"
        SUPPRESSED = "suppressed", "Unterdrückt"
        FAILED = "failed", "Versand fehlgeschlagen"

    kind = models.CharField(max_length=32)
    object_id = models.UUIDField()
    version = models.CharField(max_length=64)
    task_versions = models.JSONField(blank=True, default=dict)
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    origin = models.URLField(max_length=255, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("kind", "object_id", "version", "recipient"),
                name="decision_notification_event_recipient",
            ),
            models.UniqueConstraint(
                fields=("kind", "object_id", "version"),
                condition=models.Q(kind__in=("main_application_due", "viewing_response_due")),
                name="open_step_reminder_task_version",
            ),
        ]
        indexes = [models.Index(fields=("status", "created_at"), name="decision_notice_status_idx")]
