import json
import logging
from collections import Counter
from copy import copy
from datetime import timedelta
from io import BytesIO
from urllib.parse import urlencode
from uuid import UUID

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import Group
from django.contrib.sessions.models import Session
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import EmailMessage
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import (
    BooleanField,
    Case,
    Count,
    Exists,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.deletion import ProtectedError
from django.db.models.functions import Concat
from django.http import (
    FileResponse,
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseNotAllowed,
    JsonResponse,
    QueryDict,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.cache import never_cache
from PIL import Image

from core.mail_settings import send_repliable_mail

from .access import (
    APPLICANT_ACCESS_PERMISSION,
    EMPLOYEE_ACCESS_PERMISSION,
    ROLE_TENANT,
    applicant_required,
    employee_required,
    has_permission,
    tenant_required,
    user_management_required,
)
from .building_plans import (
    FLOOR_SHAPES,
    PLAN_REFERENCES,
    building_overview,
    floor_label,
)
from .dashboard import dashboard_context, dashboard_links, filter_application_workflow
from .decision_notifications import queue_decision_notification
from .forms import (
    ACCEPTANCE_STATUS_LABELS,
    HANDOVER_STATUS_LABELS,
    HANDOVER_TYPE_LABELS,
    METER_READING_FIELDS,
    ApartmentManagementFilterForm,
    ApartmentPhotoForm,
    ApartmentSearchForm,
    ApplicationPriorityForm,
    ApplicationProofStorageError,
    BewerbungForm,
    EligibilityApprovalForm,
    EmployeeApplicationFilterForm,
    EmployeeApplicationUnitFilterForm,
    HandoverKeyForm,
    HandoverKeyFormSet,
    HandoverProtocolFilterForm,
    HandoverProtocolForm,
    InlineRoomChecklistFormSet,
    MainApplicationForm,
    MainApplicationInvitationForm,
    MerkmalForm,
    MerkmalManagementFilterForm,
    MerkmalOptionFormSet,
    ParkingManagementFilterForm,
    RaumForm,
    RentalCompletionForm,
    RentalContractForm,
    RentalContractUploadForm,
    RoomChecklistItemForm,
    RoomChecklistPhotoUploadForm,
    RoomProtocolForm,
    SchluesselFormSet,
    StellplatzForm,
    StellplatzZuordnungForm,
    UserAccountForm,
    ViewingActionForm,
    ViewingAppointmentForm,
    ViewingProposalForm,
    WohnungForm,
    photo_content_type_from_format,
    verified_photo_content_type,
)
from .handover_lock import protocol_mutation
from .handover_photos import (
    PHOTO_SAVE_ERROR,
    HandoverPhotoStorageError,
    delete_apartment_photo,
    delete_handover_photo,
    handover_photo_upload,
    photo_upload,
    save_apartment_photo,
    save_handover_photo,
)
from .models import (
    ApartmentPhoto,
    ApplicationProof,
    ApplicationProofCategory,
    ApplicationProofCleanup,
    ApplicationReviewEvent,
    Bewerbung,
    BewerbungStatus,
    DecisionNotification,
    Merkmal,
    Person,
    Protokoll,
    ProtokollEntwurf,
    ProtokollSchluessel,
    ProtokollStatus,
    ProtokollTyp,
    Raum,
    RaumMerkmal,
    RaumMerkmalFoto,
    Raumprotokoll,
    Rental,
    ReturnedRentalContract,
    Stellplatz,
    StellplatzZuordnung,
    ViewingAppointment,
    ViewingAppointmentEvent,
    Wohnung,
    WohnungStatus,
    calculate_photo_checksum,
)
from .notification_locks import application_notification_handoff, lock_application_notifications
from .notification_preferences import USER_MAIL_TYPES, mail_allowed
from .notifications import queue_submission_notifications, queue_viewing_notifications
from .open_step_reminders import REMINDER_TYPES
from .upload_limits import upload_too_large_response
from .viewings import (
    BERLIN,
    cancel_open_viewings,
    notification_is_current,
    record_viewing_event,
    send_viewing_notification,
    viewing_eligibility_error,
)

PROTOCOL_STATUS_LABELS = {
    ProtokollStatus.OPEN: "In Bearbeitung",
    ProtokollStatus.SIGNED: "Bestätigt",
    ProtokollStatus.BLOCKED: "Gesperrt",
}
logger = logging.getLogger(__name__)

DRAFT_MAXIMUM_SIZE = 512_000
APPLICATION_PROOF_GROUPS = (
    (ApplicationProofCategory.INCOME, "income_proof", "Gehaltsnachweise"),
    (ApplicationProofCategory.IDENTITY, "identity_proof", "Identitätsnachweis"),
    (ApplicationProofCategory.CREDIT_REPORT, "credit_report_proof", "SCHUFA-Unterlage"),
)


@never_cache
@employee_required
def employee_dashboard(request: HttpRequest) -> HttpResponse:
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    section = request.GET.get("bereich")
    if section in ("bewerbungen", "rueckmeldungen", "uebergaben"):
        return redirect(dashboard_links()[section])
    return render(
        request, "wohnungsverwaltung/employee_dashboard.html", dashboard_context(request.GET)
    )


def _can_manage_handover_photos(request: HttpRequest) -> bool:
    """Use the same employee permission for photo UI and all photo endpoints."""

    return has_permission(request, EMPLOYEE_ACCESS_PERMISSION)


def _stored_photo_content_type(photo: RaumMerkmalFoto) -> str:
    """Derive a safe response MIME type from the stored image content."""

    try:
        photo.datei.open("rb")
        with Image.open(photo.datei) as image:
            image_format = image.format
            image.verify()
    except (OSError, ValueError) as error:
        raise Http404("Das gespeicherte Foto ist kein unterstütztes Bild.") from error
    finally:
        photo.datei.close()

    content_type = photo_content_type_from_format(image_format)
    if content_type is None:
        raise Http404("Das gespeicherte Foto ist kein unterstütztes Bild.")
    return content_type


def _valid_wohnung_id(wohnung_id: str | UUID | None) -> UUID | None:
    try:
        return UUID(str(wohnung_id))
    except (TypeError, ValueError):
        return None


def _valid_person_id(person_id: str | UUID | None) -> UUID | None:
    return _valid_wohnung_id(person_id)


def apartment_search(request: HttpRequest) -> HttpResponse:
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    context = _apartment_search_context(request.GET)
    units = list(context["wohnungen"].prefetch_related("photos"))
    context.update(
        rows=[
            {
                "unit": unit,
                "floor": floor_label(unit.etage),
                "photo": next(iter(unit.photos.all()), None),
            }
            for unit in units
        ],
        result_count=len(units),
        has_filters=any(request.GET.get(name) for name in context["form"].fields),
    )
    return render(request, "wohnungsverwaltung/apartment_search.html", context)


def _apartment_search_context(query) -> dict:
    form = ApartmentSearchForm(query)
    wohnungen = Wohnung.objects.available()
    if form.is_valid():
        filter_fields = {
            "groesse_min": "groesse_qm__gte",
            "groesse_max": "groesse_qm__lte",
            "kaltmiete_min": "kaltmiete__gte",
            "kaltmiete_max": "kaltmiete__lte",
            "zimmer_min": "zimmeranzahl__gte",
            "zimmer_max": "zimmeranzahl__lte",
            "etage": "etage",
        }
        filters = {
            lookup: form.cleaned_data[field_name]
            for field_name, lookup in filter_fields.items()
            if form.cleaned_data[field_name] not in (None, "")
        }
        wohnungen = wohnungen.filter(**filters)
        if any(form.cleaned_data[field] is not None for field in ("zimmer_min", "zimmer_max")):
            wohnungen = wohnungen.filter(zimmeranzahl__gt=0)
        if any(
            form.cleaned_data[field] is not None for field in ("kaltmiete_min", "kaltmiete_max")
        ):
            wohnungen = wohnungen.filter(kaltmiete__gt=0)
    else:
        wohnungen = wohnungen.none()

    return {"form": form, "wohnungen": wohnungen.order_by("etage", "wohnungsnummer")}


def building_view(request: HttpRequest) -> HttpResponse:
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    return render(
        request,
        "wohnungsverwaltung/building_view.html",
        building_overview(Wohnung.objects.order_by("-etage", "wohnungsnummer")),
    )


def floor_view(request: HttpRequest, floor_number: int) -> HttpResponse:
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    if floor_number not in FLOOR_SHAPES:
        raise Http404("Diese Etage ist nicht vorhanden.")
    units = list(Wohnung.objects.filter(etage=floor_number).order_by("wohnungsnummer"))
    if not units:
        raise Http404("Diese Etage ist nicht vorhanden.")
    shapes = FLOOR_SHAPES[floor_number]
    number_counts = Counter(unit.display_number for unit in units)
    plan_units = []
    for unit in units:
        shape = shapes.get(unit.display_number)
        if shape is None or number_counts[unit.display_number] != 1:
            continue
        points, x, y = shape
        plan_units.append({"unit": unit, "points": points, "x": x, "y": y})
    return render(
        request,
        "wohnungsverwaltung/floor_view.html",
        {
            "floor_number": floor_number,
            "floor_label": floor_label(floor_number),
            "floor_numbers": [
                (number, floor_label(number))
                for number in Wohnung.objects.filter(etage__in=FLOOR_SHAPES)
                .order_by("etage")
                .values_list("etage", flat=True)
                .distinct()
            ],
            "units": units,
            "plan_units": plan_units,
            "has_unmapped_units": len(plan_units) != len(units),
            "plan_reference": PLAN_REFERENCES[
                "ground" if floor_number == 0 else "attic" if floor_number == 4 else "regular"
            ],
        },
    )


def apartment_detail_placeholder(request: HttpRequest, unit_id: UUID) -> HttpResponse:
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    wohnung = get_object_or_404(Wohnung.objects.available(), pk=unit_id)
    return render(
        request,
        "wohnungsverwaltung/apartment_detail_placeholder.html",
        {
            "wohnung": wohnung,
            "photos": list(wohnung.photos.all()),
            "floor_label": floor_label(wohnung.etage),
            "has_floor_plan": wohnung.etage in FLOOR_SHAPES,
        },
    )


def apartment_photo(request: HttpRequest, photo_id: UUID) -> HttpResponse:
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    photos = ApartmentPhoto.objects.select_related("apartment")
    if not has_permission(request, EMPLOYEE_ACCESS_PERMISSION):
        photos = photos.filter(apartment__status=WohnungStatus.FREE)
    photo = get_object_or_404(photos, pk=photo_id)
    try:
        response = FileResponse(photo.image.open("rb"), content_type="image/jpeg")
    except OSError as error:
        raise Http404("Foto nicht verfügbar.") from error
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@employee_required
def apartment_photos(request: HttpRequest, wohnung_id: UUID) -> HttpResponse:
    if request.method not in {"GET", "POST"}:
        return HttpResponseNotAllowed(["GET", "POST"])
    apartment = get_object_or_404(Wohnung, pk=wohnung_id)
    form = ApartmentPhotoForm(request.POST or None, request.FILES or None)
    upload_error = getattr(request, "_apartment_photo_upload_error", None)
    if upload_error:
        return upload_too_large_response(upload_error)
    if request.method == "POST" and form.is_valid():
        saved = False
        try:
            with photo_upload() as stored_files:
                apartment = Wohnung.objects.select_for_update().get(pk=wohnung_id)
                if apartment.photos.count() >= settings.APARTMENT_PHOTO_MAX_COUNT:
                    form.add_error("image", "Pro Wohnung sind höchstens 12 Fotos erlaubt.")
                else:
                    photo = form.save(commit=False)
                    photo.apartment = apartment
                    save_apartment_photo(photo, stored_files)
                    saved = True
        except (HandoverPhotoStorageError, DatabaseError):
            logger.warning("Wohnungsfoto konnte nicht gespeichert werden.")
            form.add_error(
                "image", "Das Wohnungsfoto konnte nicht gespeichert werden. Bitte erneut auswählen."
            )
        else:
            if saved:
                messages.success(request, "Das Wohnungsfoto wurde gespeichert.")
                return redirect("verwaltung:apartment_photos", wohnung_id=apartment.pk)
    return render(
        request,
        "wohnungsverwaltung/apartment_photos.html",
        {
            "wohnung": apartment,
            "form": form,
            "photos": apartment.photos.all(),
        },
    )


@employee_required
def apartment_photo_delete(request: HttpRequest, wohnung_id: UUID, photo_id: UUID) -> HttpResponse:
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    try:
        with transaction.atomic():
            photo = get_object_or_404(
                ApartmentPhoto.objects.select_for_update(), pk=photo_id, apartment_id=wohnung_id
            )
            delete_apartment_photo(photo)
    except (OSError, DatabaseError):
        logger.warning("Wohnungsfoto konnte nicht entfernt werden.")
        messages.error(
            request, "Das Foto konnte nicht entfernt werden. Bitte versuchen Sie es erneut."
        )
    else:
        messages.success(request, "Das Wohnungsfoto wurde entfernt.")
    return redirect("verwaltung:apartment_photos", wohnung_id=wohnung_id)


def pre_application_preview(request: HttpRequest) -> HttpResponse:
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    return render(
        request,
        "wohnungsverwaltung/pre_application_preview.html",
        {"form": BewerbungForm(applicant=Person())},
    )


@login_required
def viewing_request(request: HttpRequest, unit_id: UUID) -> HttpResponse:
    unit = get_object_or_404(Wohnung.objects.available(), pk=unit_id)
    if (
        request.user.has_perm(APPLICANT_ACCESS_PERMISSION)
        and getattr(request.user, "person_profile", None) is not None
    ):
        return redirect("wohnungsverwaltung:pre_application_create_for_unit", unit_id=unit.pk)
    return render(
        request,
        "wohnungsverwaltung/viewing_request_unavailable.html",
        {
            "wohnung": unit,
            "missing_profile": request.user.has_perm(APPLICANT_ACCESS_PERMISSION),
        },
    )


def _applicant_for_user(request: HttpRequest) -> Person:
    applicant = getattr(request.user, "person_profile", None)
    if applicant is None:
        raise PermissionDenied("Dem Benutzerkonto ist keine Person zugeordnet.")
    return applicant


@applicant_required
def pre_application_create(request: HttpRequest, unit_id: UUID | None = None) -> HttpResponse:
    applicant = _applicant_for_user(request)
    if unit_id is None and request.method == "GET":
        return redirect("wohnungsverwaltung_public:apartment_search")
    unit = None
    if unit_id is not None:
        unit = get_object_or_404(Wohnung.objects.available(), pk=unit_id)

    form = BewerbungForm(request.POST or None, applicant=applicant, unit=unit)
    application_created = False
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                selected_unit = (
                    Wohnung.objects.select_for_update()
                    .available()
                    .filter(pk=form.cleaned_data["wohnung"].pk)
                    .first()
                )
                if selected_unit is None:
                    form.add_error("wohnung", "Die Wohnung ist nicht mehr verfügbar.")
                else:
                    form.instance.wohnung = selected_unit
                    exceeds_occupancy_limit = (
                        selected_unit.max_occupants is not None
                        and form.instance.personenanzahl > selected_unit.max_occupants
                    )
                    if exceeds_occupancy_limit:
                        form.instance.status = BewerbungStatus.DECLINED
                    application = form.save()
                    if exceeds_occupancy_limit:
                        rejection = ApplicationReviewEvent.objects.create(
                            application=application,
                            kind=ApplicationReviewEvent.Kind.OCCUPANCY_DECLINED,
                            to_value=BewerbungStatus.DECLINED,
                            reason=selected_unit.occupancy_decline_reason(
                                application.personenanzahl
                            ),
                            requirements_version=selected_unit.requirements_version,
                        )
                        queue_decision_notification(
                            "application_rejected",
                            application.pk,
                            rejection.pk,
                            applicant.user_id,
                            origin=request.build_absolute_uri("/"),
                        )
                    else:
                        queue_submission_notifications(
                            application, "pre", request.build_absolute_uri("/")
                        )
                    application_created = True
        except IntegrityError:
            form.add_error(
                None,
                "Sie haben bereits eine offene Bewerbung. Bitte warten Sie deren Abschluss ab.",
            )
        if application_created:
            if exceeds_occupancy_limit:
                messages.warning(
                    request,
                    "Ihre Bewerbung wurde gespeichert und wegen der überschrittenen "
                    "Personenhöchstzahl abgelehnt.",
                )
            else:
                success_message = (
                    "Ihre Besichtigungsanfrage wurde gespeichert. "
                    "Ein Termin wird separat bestätigt."
                    if unit is not None
                    else "Ihre Bewerbung wurde erfolgreich gespeichert."
                )
                messages.success(request, success_message)
            return redirect("wohnungsverwaltung:pre_application_list")

    return render(
        request,
        "wohnungsverwaltung/pre_application_form.html",
        {
            "form": form,
            "unit_is_preselected": unit is not None,
            "selected_unit": unit,
            "selected_floor_label": floor_label(unit.etage) if unit else "",
        },
    )


@never_cache
@applicant_required
def pre_application_list(request: HttpRequest) -> HttpResponse:
    applicant = _applicant_for_user(request)
    applications = (
        Bewerbung.objects.filter(person=applicant)
        .select_related("wohnung", "rental")
        .prefetch_related(
            "viewings",
            Prefetch(
                "review_events",
                queryset=ApplicationReviewEvent.objects.filter(
                    kind=ApplicationReviewEvent.Kind.OCCUPANCY_DECLINED
                ).only("application_id", "reason", "created_at"),
                to_attr="occupancy_decline_events",
            ),
            Prefetch(
                "review_events",
                queryset=ApplicationReviewEvent.objects.filter(
                    kind=ApplicationReviewEvent.Kind.UNIT_RENTED_DECLINED
                ).only("application_id"),
                to_attr="unit_rented_decline_events",
            ),
        )
        .order_by("-created_at")
    )
    return render(
        request,
        "wohnungsverwaltung/pre_application_list.html",
        {
            "applications": applications,
            "active_application": applications.filter(
                status=BewerbungStatus.OPEN,
                interest_withdrawn_at__isnull=True,
            ).first(),
        },
    )


def _main_application_context(application, form):
    groups = _application_proof_groups(application)
    return {
        "application": application,
        "form": form,
        "proof_groups": groups,
        "proof_count": sum(bool(group["documents"]) for group in groups),
        "contract_return_form": (
            RentalContractUploadForm() if _can_upload_returned_contract(application) else None
        ),
    }


def _stored_file_size_display(file_field) -> str:
    try:
        size = file_field.size
    except (NotImplementedError, OSError):
        return "Größe nicht verfügbar"

    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size / (1024 * 1024):.1f} MiB"


def _application_proof_groups(
    application: Bewerbung,
    *,
    employee: bool = False,
) -> list[dict]:
    legacy_download_view = (
        "wohnungsverwaltung:employee_application_document"
        if employee
        else "wohnungsverwaltung:applicant_application_document"
    )
    proof_download_view = (
        "wohnungsverwaltung:employee_application_proof_download"
        if employee
        else "wohnungsverwaltung:applicant_application_proof_download"
    )
    uploaded_by_category = {
        category: [] for category, _field_name, _label in APPLICATION_PROOF_GROUPS
    }
    for proof in application.proof_files.all():
        uploaded_by_category[proof.category].append(proof)

    groups = []
    for category, legacy_field, label in APPLICATION_PROOF_GROUPS:
        documents = []
        legacy_file = getattr(application, legacy_field)
        if legacy_file:
            original_name = getattr(application, f"{legacy_field}_original_name")
            documents.append(
                {
                    "name": original_name or "Dateiname dieses älteren Uploads nicht erfasst",
                    "size_display": _stored_file_size_display(legacy_file),
                    "delete_id": f"legacy:{legacy_field}",
                    "download_url": reverse(
                        legacy_download_view,
                        args=(application.pk, legacy_field),
                    ),
                    "can_remove": application.submitted_at is None,
                }
            )

        for proof in uploaded_by_category[category]:
            documents.append(
                {
                    "name": proof.original_name,
                    "size_display": _stored_file_size_display(proof.file),
                    "delete_id": str(proof.pk),
                    "download_url": reverse(
                        proof_download_view,
                        args=(application.pk, proof.pk),
                    ),
                    "can_remove": application.submitted_at is None,
                }
            )

        groups.append(
            {
                "field_name": legacy_field,
                "label": label,
                "documents": documents,
            }
        )
    return groups


def _application_proof_count(application: Bewerbung, category: str, legacy_field: str) -> int:
    return (
        int(bool(getattr(application, legacy_field)))
        + application.proof_files.filter(category=category).count()
    )


def _remove_application_proof(
    request: HttpRequest,
    application: Bewerbung,
    application_id: UUID,
) -> HttpResponse:
    reference = request.POST.get("remove_proof", "")
    if reference.startswith("legacy:"):
        legacy_field = reference.removeprefix("legacy:")
        category = next(
            (
                category
                for category, field_name, _label in APPLICATION_PROOF_GROUPS
                if field_name == legacy_field
            ),
            None,
        )
        if category is None:
            raise Http404("Dieser Nachweis existiert nicht.")

        proof_file = getattr(application, legacy_field)
        if not proof_file:
            raise Http404("Dieser Nachweis wurde bereits entfernt.")
        if (
            application.submitted_at is not None
            and _application_proof_count(application, category, legacy_field) <= 1
        ):
            messages.error(
                request,
                "Nach der Einreichung muss pro Kategorie mindestens ein Nachweis vorliegen. "
                "Laden Sie zuerst eine Ersatzdatei hoch.",
            )
            return redirect(
                "wohnungsverwaltung:main_application_status", application_id=application_id
            )

        storage, stored_name = proof_file.storage, proof_file.name
        original_name_field = f"{legacy_field}_original_name"
        with transaction.atomic():
            setattr(application, legacy_field, "")
            setattr(application, original_name_field, "")
            application.save(update_fields=(legacy_field, original_name_field, "updated_at"))
            _queue_application_proof_deletion(storage, stored_name)
    else:
        try:
            proof_id = UUID(reference)
        except ValueError as error:
            raise Http404("Dieser Nachweis existiert nicht.") from error
        proof = get_object_or_404(
            ApplicationProof.objects.filter(application=application),
            pk=proof_id,
        )
        if (
            application.submitted_at is not None
            and _application_proof_count(
                application,
                proof.category,
                next(
                    field_name
                    for category, field_name, _label in APPLICATION_PROOF_GROUPS
                    if category == proof.category
                ),
            )
            <= 1
        ):
            messages.error(
                request,
                "Nach der Einreichung muss pro Kategorie mindestens ein Nachweis vorliegen. "
                "Laden Sie zuerst eine Ersatzdatei hoch.",
            )
            return redirect(
                "wohnungsverwaltung:main_application_status", application_id=application_id
            )

        storage, stored_name = proof.file.storage, proof.file.name
        with transaction.atomic():
            proof.delete()
            _queue_application_proof_deletion(storage, stored_name)

    return redirect("wohnungsverwaltung:main_application_status", application_id=application_id)


def _queue_application_proof_deletion(storage, stored_name: str) -> None:
    """Persist deletion intent together with removal of the document reference."""
    cleanup, _created = ApplicationProofCleanup.objects.get_or_create(storage_name=stored_name)

    def delete_after_commit():
        try:
            storage.delete(stored_name)
            cleanup.delete()
        except Exception as error:
            logger.error(
                "Could not delete stored application proof %s (%s); cleanup remains queued.",
                stored_name,
                type(error).__name__,
            )

    transaction.on_commit(delete_after_commit)


@never_cache
@applicant_required
def main_application_status(request: HttpRequest, application_id: UUID) -> HttpResponse:
    if request.method not in {"GET", "POST"}:
        return HttpResponseNotAllowed(["GET", "POST"])

    applicant = _applicant_for_user(request)
    eligible_applications = Bewerbung.objects.filter(
        person=applicant,
        status=BewerbungStatus.OPEN,
        interest_withdrawn_at__isnull=True,
        main_application_unlocked=True,
    )

    if request.method == "GET":
        application = get_object_or_404(
            eligible_applications.select_related("wohnung"),
            pk=application_id,
        )
        form = MainApplicationForm(instance=application)
    else:
        post_data = request.POST
        uploaded_files = request.FILES
        upload_error = getattr(request, "_main_application_upload_error", None)
        form = None
        application = None
        action = None
        form_is_valid = False

        try:
            with transaction.atomic():
                lock_application_notifications(application_id)
                # All mutations of this application serialize on the same row. Recheck
                # access and submission state only after acquiring the lock.
                application = get_object_or_404(
                    eligible_applications.select_for_update(),
                    pk=application_id,
                )
                if application.submitted_at is not None:
                    raise PermissionDenied(
                        "Eine eingereichte Hauptbewerbung kann nicht mehr geändert werden."
                    )
                if upload_error:
                    return upload_too_large_response(upload_error)
                if "remove_proof" in post_data:
                    removal_response = _remove_application_proof(
                        request, application, application_id
                    )
                else:
                    form = MainApplicationForm(
                        post_data,
                        uploaded_files,
                        instance=application,
                    )
                    form_is_valid = form.is_valid()
                    if form_is_valid:
                        action = form.cleaned_data["action"]
                        form.save_uploaded_proofs()
                        if action == "submit":
                            application.submitted_at = timezone.now()
                            application.save(update_fields=("submitted_at", "updated_at"))
                            queue_submission_notifications(
                                application, "main", request.build_absolute_uri("/")
                            )
                        else:
                            application.save(update_fields=("updated_at",))
            if "remove_proof" in post_data:
                messages.success(request, "Der Nachweis wurde aus dem Entwurf entfernt.")
                return removal_response

        except (ApplicationProofStorageError, DatabaseError) as error:
            if form is None or application is None:
                if application is not None and "remove_proof" in post_data:
                    logger.error(
                        "Main application proof removal failed (%s).", type(error).__name__
                    )
                    messages.error(
                        request,
                        "Der Nachweis konnte nicht entfernt werden. Bitte versuchen Sie es erneut.",
                    )
                    return redirect(
                        "wohnungsverwaltung:main_application_status", application_id=application_id
                    )
                raise

            cleanup_failures = form.cleanup_stored_proof_files()
            for storage, stored_name in cleanup_failures:
                try:
                    ApplicationProofCleanup.objects.get_or_create(storage_name=stored_name)
                except DatabaseError as cleanup_error:
                    logger.error(
                        "Could not persist cleanup job for application proof %s (%s).",
                        stored_name,
                        type(cleanup_error).__name__,
                    )
            logger.error(
                "Main application proof persistence failed (%s).",
                type(error).__name__,
            )
            application.refresh_from_db()
            form.instance = application
            form.add_error(
                None,
                "Dateien konnten nicht sicher gespeichert werden. Bitte versuchen Sie es erneut.",
            )
            return render(
                request,
                "wohnungsverwaltung/main_application_status.html",
                _main_application_context(application, form),
            )

        if not form_is_valid:
            return render(
                request,
                "wohnungsverwaltung/main_application_status.html",
                _main_application_context(application, form),
            )

        if action == "submit":
            messages.success(request, "Ihre Hauptbewerbung wurde erfolgreich eingereicht.")
        else:
            messages.success(request, "Ihr Entwurf wurde gespeichert.")
        return redirect(
            "wohnungsverwaltung:main_application_status",
            application_id=application.pk,
        )

    return render(
        request,
        "wohnungsverwaltung/main_application_status.html",
        _main_application_context(application, form),
    )


def _can_upload_returned_contract(application):
    return (
        application.acceptance_eligible
        and application.main_application_accessible
        and application.accepted_at is not None
        and not hasattr(application, "rental")
        and application.contract_progress == ApplicationReviewEvent.Kind.CONTRACT_SENT
    )


@never_cache
@applicant_required
def applicant_contract_return_upload(request, application_id):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    applicant = _applicant_for_user(request)
    application = get_object_or_404(Bewerbung, pk=application_id, person=applicant)
    detail = redirect("wohnungsverwaltung:main_application_status", application_id=application_id)
    if not _can_upload_returned_contract(application):
        messages.info(request, "Für diese Bewerbung ist derzeit kein Vertragsupload möglich.")
        return detail

    form = RentalContractUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        for error in form.errors.get("contract", ()):
            messages.error(request, error)
        return detail

    with transaction.atomic():
        application = _lock_viewing_application(application_id)
        if application.person.user_id != request.user.pk:
            raise Http404
        if not _can_upload_returned_contract(application):
            messages.info(request, "Für diese Bewerbung ist derzeit kein Vertragsupload möglich.")
            return detail
        ReturnedRentalContract.objects.create(
            application=application, pdf=form.cleaned_data["contract"].read()
        )
        event = application.review_events.create(
            kind=ApplicationReviewEvent.Kind.CONTRACT_RETURN_RECORDED,
            actor=request.user,
        )
        queue_decision_notification(
            "contract_return_recorded",
            application.pk,
            event.pk,
            origin=request.build_absolute_uri("/"),
        )

    messages.success(request, "Der unterschriebene Mietvertrag wurde eingereicht.")
    return detail


@never_cache
@employee_required
def employee_returned_contract_download(request, application_id):
    if request.method not in {"GET", "HEAD"}:
        return HttpResponseNotAllowed(["GET", "HEAD"])
    contract = get_object_or_404(ReturnedRentalContract, application_id=application_id)
    response = FileResponse(
        BytesIO(contract.pdf),
        as_attachment=True,
        filename="Mietvertrag-unterschrieben.pdf",
        content_type="application/pdf",
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _table_filter_context(form, groups, *, persistent=None, inline_fields=()):
    """Share GET form state and presentation across management tables."""
    persistent = {key: str(value) for key, value in (persistent or {}).items() if value != ""}
    values = {}
    for field in form:
        value = field.value()
        if isinstance(value, (list, tuple)):
            value = [str(item) for item in value if item not in (None, "")]
        elif value not in (None, ""):
            value = str(value)
        if value not in (None, "", []):
            values[field.name] = value
    params = persistent | values

    def query_url(parameters):
        return "?" + urlencode(parameters, doseq=True) if parameters else "?"

    def hidden_pairs(parameters):
        pairs = []
        for name, value in parameters.items():
            if isinstance(value, (list, tuple)):
                pairs.extend((name, item) for item in value)
            else:
                pairs.append((name, value))
        return pairs

    active_filters = []
    for field in form:
        if field.name not in values or field.name == "sort":
            continue
        value = values[field.name]
        choices = {str(key): label for key, label in getattr(field.field, "choices", ())}
        if isinstance(value, list):
            display = ", ".join(str(choices.get(item, item)) for item in value)
        else:
            display = choices.get(value, value)
        if field.errors:
            raw_value = ", ".join(value) if isinstance(value, list) else value
            display = f"{raw_value} (ungültig)"
        active_filters.append(
            {
                "name": field.name,
                "label": field.label,
                "value": display,
                "remove_url": query_url(
                    {key: val for key, val in params.items() if key != field.name}
                ),
            }
        )

    filter_groups = {}
    for name, label, field_names in groups:
        group = {
            "name": name,
            "label": label,
            "hidden_values": hidden_pairs(
                {key: val for key, val in params.items() if key not in field_names}
            ),
        }
        for placement in ("desktop", "mobile"):
            # BoundField caches refer to their parent form, so each placement gets
            # its own cache and IDs while sharing the validated fields and errors.
            placed_form = copy(form)
            placed_form.auto_id = f"{placement}_filter_%s"
            placed_form._bound_fields_cache = {}
            group[placement + "_fields"] = [placed_form[field] for field in field_names]
        filter_groups[name] = group
    filter_query = QueryDict(mutable=True)
    for name, value in params.items():
        filter_query.setlist(name, value if isinstance(value, (list, tuple)) else [value])
    return {
        "filter_groups": filter_groups,
        "active_filters": active_filters,
        "reset_filters_url": query_url(persistent),
        "filter_query": filter_query,
        "inline_hidden_values": hidden_pairs(
            {key: val for key, val in params.items() if key not in inline_fields}
        ),
    }


@never_cache
@employee_required
def employee_application_list(request: HttpRequest) -> HttpResponse:
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    context = {}
    now = timezone.now()
    if "wohnung" in request.GET:
        unit_id = _valid_wohnung_id(request.GET.get("wohnung"))
        if unit_id is None:
            raise Http404("Diese Wohnung existiert nicht.")
        unit = get_object_or_404(Wohnung, pk=unit_id)
        filters = EmployeeApplicationFilterForm(request.GET)
        filters.is_valid()
        cleaned_filters = filters.cleaned_data
        workflow = cleaned_filters.get("workflow", "")
        pet_review_mismatch = Q(haustiere=True) if unit.pet_review_required is True else Q()
        pet_review_expression = (
            Case(
                When(pet_review_mismatch, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            )
            if pet_review_mismatch
            else Value(False, output_field=BooleanField())
        )
        occupancy_mismatch_expression = (
            Case(
                When(personenanzahl__gt=unit.max_occupants, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            )
            if unit.max_occupants is not None
            else Value(False, output_field=BooleanField())
        )
        latest_invitation_status = (
            ApplicationReviewEvent.objects.filter(
                application_id=OuterRef("pk"),
                kind__in=(
                    ApplicationReviewEvent.Kind.INVITATION_SENT,
                    ApplicationReviewEvent.Kind.INVITATION_FAILED,
                    ApplicationReviewEvent.Kind.INVITATION_SUPPRESSED,
                ),
            )
            .order_by("-created_at", "-review_event_id")
            .values("kind")[:1]
        )
        applications = (
            Bewerbung.objects.filter(wohnung=unit)
            .select_related("person", "wohnung")
            .annotate(
                latest_viewing_status=Subquery(
                    ViewingAppointment.objects.filter(application_id=OuterRef("pk")).values(
                        "status"
                    )[:1]
                ),
                latest_viewing_start=Subquery(
                    ViewingAppointment.objects.filter(application_id=OuterRef("pk")).values(
                        "starts_at"
                    )[:1]
                ),
                latest_viewing_end=Subquery(
                    ViewingAppointment.objects.filter(application_id=OuterRef("pk")).values(
                        "ends_at"
                    )[:1]
                ),
                requires_pet_review=pet_review_expression,
                occupancy_mismatch=occupancy_mismatch_expression,
                latest_invitation_status=Subquery(latest_invitation_status),
                has_current_suitability_approval=Exists(
                    ApplicationReviewEvent.objects.filter(
                        application_id=OuterRef("pk"),
                        kind=ApplicationReviewEvent.Kind.ELIGIBILITY_APPROVED,
                        requirements_version=unit.requirements_version,
                    )
                ),
            )
        )
        applications = filter_application_workflow(applications, workflow, now)
        if cleaned_filters.get("q"):
            query = cleaned_filters["q"]
            applications = applications.alias(
                applicant_name=Concat("person__vorname", Value(" "), "person__nachname")
            ).filter(Q(applicant_name__icontains=query) | Q(person__email__icontains=query))
        if cleaned_filters.get("viewing_status") == "none":
            applications = applications.filter(latest_viewing_status__isnull=True)
        elif cleaned_filters.get("viewing_status"):
            applications = applications.filter(
                latest_viewing_status=cleaned_filters["viewing_status"]
            )
        if cleaned_filters.get("people"):
            applications = applications.filter(personenanzahl=cleaned_filters["people"])
        if cleaned_filters.get("status") == "withdrawn":
            applications = applications.filter(interest_withdrawn_at__isnull=False)
        elif cleaned_filters.get("status"):
            applications = applications.filter(status=cleaned_filters["status"])
            if cleaned_filters["status"] == BewerbungStatus.OPEN:
                applications = applications.filter(interest_withdrawn_at__isnull=True)
        if cleaned_filters.get("main_status") == "pending":
            applications = applications.filter(
                main_application_unlocked=False, submitted_at__isnull=True
            )
        elif cleaned_filters.get("main_status") == "unlocked":
            applications = applications.filter(
                main_application_unlocked=True, submitted_at__isnull=True
            )
        elif cleaned_filters.get("main_status") == "submitted":
            applications = applications.filter(submitted_at__isnull=False)
        if cleaned_filters.get("priority"):
            applications = applications.filter(review_priority=cleaned_filters["priority"])
        if cleaned_filters.get("created_from"):
            applications = applications.filter(
                created_at__date__gte=cleaned_filters["created_from"]
            )
        if cleaned_filters.get("created_to"):
            applications = applications.filter(created_at__date__lte=cleaned_filters["created_to"])

        segment = request.GET.get("segment", "all" if workflow else "matching")
        if segment not in {"matching", "review", "all"}:
            segment = "matching"
        if segment == "matching":
            applications = applications.filter(
                status=BewerbungStatus.OPEN,
                interest_withdrawn_at__isnull=True,
                occupancy_mismatch=False,
            ).filter(Q(requires_pet_review=False) | Q(has_current_suitability_approval=True))
        elif segment == "review":
            applications = applications.filter(
                status=BewerbungStatus.OPEN,
                interest_withdrawn_at__isnull=True,
                occupancy_mismatch=False,
                requires_pet_review=True,
                has_current_suitability_approval=False,
            )
        if cleaned_filters.get("sort") == "priority":
            applications = applications.order_by("-review_priority", "-created_at", "pk")
        else:
            applications = applications.order_by("-created_at", "pk")

        page = Paginator(applications, 20).get_page(request.GET.get("page"))
        context.update(
            _table_filter_context(
                filters,
                (
                    ("applicant", "Bewerber", ("people", "priority")),
                    ("status", "Bearbeitung", ("status", "workflow")),
                    ("main", "Hauptbewerbungsstatus", ("main_status",)),
                    ("viewing", "Besichtigung", ("viewing_status",)),
                    ("created", "Anfrage eingegangen", ("created_from", "created_to")),
                ),
                persistent={
                    "wohnung": unit.pk,
                    "segment": segment if "segment" in request.GET else "",
                    "sort": cleaned_filters.get("sort", ""),
                },
                inline_fields=("q", "sort"),
            )
        )
        context.update(
            unit=unit,
            applications=page,
            page_obj=page,
            filters=filters,
            segment=segment,
            requirements_open=(unit.max_occupants is None or unit.pet_review_required is None),
            unit_application_count=Bewerbung.objects.filter(wohnung=unit).count(),
            application_index_url=reverse("wohnungsverwaltung:employee_application_list")
            + ("?" + urlencode({"workflow": workflow}) if workflow else ""),
        )
    else:
        filters = EmployeeApplicationUnitFilterForm(
            request.GET,
            floors=Wohnung.objects.order_by("etage").values_list("etage", flat=True).distinct(),
            room_counts=Wohnung.objects.order_by("zimmeranzahl")
            .values_list("zimmeranzahl", flat=True)
            .distinct(),
        )
        filters.is_valid()
        cleaned_filters = filters.cleaned_data
        workflow = cleaned_filters.get("workflow", "")
        if workflow:
            matching = filter_application_workflow(Bewerbung.objects.all(), workflow, now)
            units = Wohnung.objects.annotate(
                application_count=Count(
                    "bewerbungen",
                    filter=Q(bewerbungen__pk__in=matching.values("pk")),
                )
            ).filter(application_count__gt=0)
        else:
            units = Wohnung.objects.annotate(application_count=Count("bewerbungen"))
        if cleaned_filters.get("floor"):
            units = units.filter(etage__in=cleaned_filters["floor"])
        if cleaned_filters.get("rooms"):
            units = units.filter(zimmeranzahl__in=cleaned_filters["rooms"])

        default_order = ("gebaeudenummer", "wohnungsnummer", "pk")
        if cleaned_filters.get("application_sort") == "asc":
            units = units.order_by("application_count", *default_order)
        elif cleaned_filters.get("application_sort") == "desc":
            units = units.order_by("-application_count", *default_order)
        else:
            units = units.order_by(*default_order)

        context.update(
            _table_filter_context(
                filters,
                (
                    ("apartment", "Wohnung", ("floor", "rooms")),
                    ("application_count", "Bewerbungen", ("application_sort", "workflow")),
                ),
            )
        )
        context.update(
            units=units,
            filters=filters,
            inventory_exists=Wohnung.objects.exists(),
        )

    context["workflow"] = workflow
    return render(
        request,
        "wohnungsverwaltung/employee_application_list.html",
        context,
    )


@never_cache
@employee_required
def employee_application_detail(request: HttpRequest, application_id: UUID) -> HttpResponse:
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    return _employee_application_detail_response(request, application_id)


def _employee_application_detail_response(
    request,
    application_id,
    viewing_form=None,
    editing_form=None,
    status=200,
    contract_form=None,
    rental_form=None,
    contract_notice="",
    rental_notice="",
):
    application = get_object_or_404(
        Bewerbung.objects.select_related("person__user", "wohnung").prefetch_related(
            "bewerbung_stellplaetze__stellplatz"
        ),
        pk=application_id,
    )
    viewings = list(
        application.viewings.prefetch_related(
            Prefetch("events", queryset=ViewingAppointmentEvent.objects.select_related("actor"))
        )
    )
    eligibility_error = viewing_eligibility_error(application)
    for appointment in viewings:
        appointment.application = application
        appointment.can_use_proposal = (
            not eligibility_error
            and appointment.proposed_start is not None
            and appointment.proposed_start > timezone.now()
            and appointment.can_propose
        )
        events = list(appointment.events.all())
        appointment.current_notice = next(
            (
                event
                for event in events
                if event.notification_status != "none"
                and notification_is_current(
                    event, appointment, latest_appointment_id=viewings[0].pk
                )
            ),
            None,
        )
        appointment.edit_form = ViewingAppointmentForm(
            appointment=appointment, auto_id=f"id_viewing_{appointment.pk}_%s"
        )
        if editing_form is not None and editing_form[0] == appointment.pk:
            appointment.edit_form = editing_form[1]
    selected_proposal = None
    if viewing_form is None:
        initial = {"action": "schedule"}
        if proposal_id := request.GET.get("proposal"):
            proposal = next((item for item in viewings if str(item.pk) == proposal_id), None)
            if proposal is None:
                raise Http404
            if proposal.can_use_proposal:
                selected_proposal = proposal
                start = timezone.localtime(proposal.proposed_start, BERLIN)
                end = start + timedelta(minutes=30)
                initial.update(
                    date=start.date(),
                    start_time=start.time(),
                    end_time=end.time() if end.date() == start.date() else None,
                )
            else:
                messages.warning(
                    request,
                    "Dieser Vorschlag kann nicht mehr übernommen werden. "
                    "Bitte prüfen Sie den aktuellen Termin- und Bewerbungsstand.",
                )
        viewing_form = ViewingAppointmentForm(auto_id="id_viewing_create_%s", initial=initial)
    invitation_event = application.review_events.filter(
        kind__in=(
            ApplicationReviewEvent.Kind.INVITATION_SENT,
            ApplicationReviewEvent.Kind.INVITATION_FAILED,
            ApplicationReviewEvent.Kind.INVITATION_SUPPRESSED,
        )
    ).first()
    return render(
        request,
        "wohnungsverwaltung/employee_application_detail.html",
        {
            "application": application,
            "viewings": viewings,
            "viewing_now": timezone.now(),
            "viewing_form": viewing_form,
            "selected_proposal": selected_proposal,
            "viewing_eligibility_error": eligibility_error,
            "has_open_viewing": any(appointment.is_open for appointment in viewings),
            "has_completed_viewing": any(
                appointment.status == "completed" for appointment in viewings
            ),
            "suitability_flags": application.suitability_review_flags,
            "can_approve_suitability": (
                application.status == BewerbungStatus.OPEN
                and application.interest_withdrawn_at is None
            ),
            "has_current_suitability_approval": application.review_events.filter(
                kind=ApplicationReviewEvent.Kind.ELIGIBILITY_APPROVED,
                requirements_version=application.wohnung.requirements_version,
            ).exists(),
            "review_events": list(application.review_events.select_related("actor")),
            "returned_contract_available": ReturnedRentalContract.objects.filter(
                application=application
            ).exists(),
            "contract_sent_event": application.review_events.filter(
                kind=ApplicationReviewEvent.Kind.CONTRACT_SENT
            )
            .order_by("-created_at")
            .first(),
            "contract_return_recorded": application.review_events.filter(
                kind=ApplicationReviewEvent.Kind.CONTRACT_RETURN_RECORDED
            ).exists(),
            "reminders": [
                (USER_MAIL_TYPES[notice.kind][1], notice)
                for notice in DecisionNotification.objects.filter(
                    object_id=application.pk, kind__in=REMINDER_TYPES
                ).order_by("-created_at", "-pk")
            ],
            "priority_form": ApplicationPriorityForm(
                initial={"priority": application.review_priority}, auto_id="id_priority_%s"
            ),
            "eligibility_form": EligibilityApprovalForm(auto_id="id_eligibility_%s"),
            "invitation_form": MainApplicationInvitationForm(auto_id="id_invitation_%s"),
            "contract_form": (
                contract_form
                if contract_form is not None
                else RentalContractForm(application=application)
            ),
            "contract_notice": contract_notice,
            "invitation_event": invitation_event,
            "rental_form": (
                rental_form
                if rental_form is not None
                else RentalCompletionForm(
                    application=application,
                    initial={"account": application.person.user_id},
                    auto_id="id_rental_%s",
                )
            ),
            "rental_notice": rental_notice,
            "rental_completed": (
                application.accepted_at is not None
                and Rental.objects.filter(application=application).exists()
            ),
            "invitation_url": reverse(
                "wohnungsverwaltung:employee_application_invitation_resend",
                args=[application.pk],
            ),
            "proof_groups": (
                _application_proof_groups(application, employee=True)
                if application.submitted_at is not None
                else []
            ),
        },
        status=status,
    )


@never_cache
@employee_required
def employee_application_accept(request, application_id):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    with transaction.atomic():
        application = _lock_viewing_application(application_id)
        if not application.acceptance_eligible:
            messages.error(request, "Diese Bewerbung kann nicht angenommen werden.")
        elif application.accepted_at is None:
            person = Person.objects.select_for_update().get(pk=application.person_id)
            other_acceptance = Bewerbung.objects.filter(
                wohnung=application.wohnung,
                status=BewerbungStatus.OPEN,
                interest_withdrawn_at__isnull=True,
                accepted_at__isnull=False,
            ).exclude(pk=application.pk)
            if (
                application.wohnung.status != WohnungStatus.FREE
                or person.wohnung_id not in (None, application.wohnung_id)
                or other_acceptance.exists()
                or Rental.objects.filter(wohnung=application.wohnung).exists()
            ):
                messages.error(request, "Bitte klären Sie zuerst die bestehende Wohnungszuordnung.")
                return redirect(
                    "wohnungsverwaltung:employee_application_detail", application_id=application_id
                )
            if person.wohnung_id is None:
                person.wohnung_id = application.wohnung_id
                person.save(update_fields=["wohnung", "updated_at"])
                application.assigned_on_acceptance = True
            application.accepted_at = timezone.now()
            application.save(update_fields=["accepted_at", "assigned_on_acceptance", "updated_at"])
            ApplicationReviewEvent.objects.create(
                application=application,
                actor=request.user,
                kind=ApplicationReviewEvent.Kind.ACCEPTED,
            )
            queue_decision_notification(
                "application_accepted",
                application.pk,
                application.accepted_at,
                application.person.user_id,
                origin=request.build_absolute_uri("/"),
            )
            messages.success(request, "Bewerbung angenommen.")
    return redirect("wohnungsverwaltung:employee_application_detail", application_id=application_id)


def _current_employee_for_contract_action(request):
    # PDF parsing can outlast an account change or a session revocation.
    actor = get_user_model().objects.filter(pk=request.user.pk, is_active=True).first()
    if (
        actor is None
        or not actor.has_perm(EMPLOYEE_ACCESS_PERMISSION)
        or any(
            getattr(actor, field) != getattr(request.user, field)
            for field in ("password", "username", "email")
        )
        or not Session.objects.filter(
            session_key=request.session.session_key, expire_date__gt=timezone.now()
        ).exists()
    ):
        raise PermissionDenied(
            "Ihre Versandberechtigung ist nicht mehr gültig. Bitte melden Sie sich erneut an."
        )

    return actor


@never_cache
@employee_required
def employee_application_send_contract(request, application_id):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    application = get_object_or_404(
        Bewerbung.objects.select_related("person", "wohnung"), pk=application_id
    )
    detail = redirect(
        "wohnungsverwaltung:employee_application_detail", application_id=application_id
    )
    if not application.acceptance_eligible or application.accepted_at is None:
        messages.error(request, "Der Versand ist nur für eine angenommene Bewerbung möglich.")
        return detail

    form = RentalContractForm(request.POST, request.FILES, application=application)
    if not form.is_valid():
        return _employee_application_detail_response(
            request, application_id, status=400, contract_form=form
        )

    with application_notification_handoff(application_id):
        actor = _current_employee_for_contract_action(request)

        application.refresh_from_db()
        if not application.acceptance_eligible or application.accepted_at is None:
            messages.error(request, "Der Versand ist nur für eine angenommene Bewerbung möglich.")
            return detail

        progress = application.contract_progress
        if progress == ApplicationReviewEvent.Kind.CONTRACT_RETURN_RECORDED:
            messages.info(request, "Der Vertragsrücklauf wurde bereits erfasst.")
            return detail
        if not application.main_application_accessible or hasattr(application, "rental"):
            messages.error(request, "Für diese Bewerbung kann kein Mietvertrag versendet werden.")
            return detail
        if progress == ApplicationReviewEvent.Kind.CONTRACT_SENT:
            messages.info(request, "Der Mietvertrag wurde bereits zum Versand übergeben.")
            return detail

        # Capture once after PDF validation. Comparison and send must use this same value.
        recipient = application.person.email
        if form.cleaned_data["recipient_confirmation"] != form.recipient_payload(
            application, recipient
        ):
            return _employee_application_detail_response(
                request,
                application_id,
                status=409,
                contract_notice=(
                    "Die Empfängeradresse hat sich geändert oder die Empfängerbestätigung gehört "
                    "nicht mehr zu dieser Bewerbung. Es wurde keine E-Mail versendet. "
                    "Bitte prüfen Sie den angezeigten Empfänger erneut und wählen Sie "
                    "den Mietvertrag nochmals aus."
                ),
            )

        status_url = request.build_absolute_uri(reverse("wohnungsverwaltung:pre_application_list"))
        sent = 0
        failure_message = (
            "Der Mietvertrag konnte nicht versendet werden. Prüfen Sie die Empfängeradresse "
            "oder versuchen Sie es erneut."
        )
        if settings.EMAIL_BACKEND in {
            "django.core.mail.backends.console.EmailBackend",
            "django.core.mail.backends.filebased.EmailBackend",
            "django.core.mail.backends.dummy.EmailBackend",
        }:
            failure_message = "Der E-Mail-Versand für Mietverträge ist nicht aktiv."
        else:
            try:
                validate_email(recipient)
                body = (
                    "Guten Tag,\n\n"
                    f"die Verwaltung hat Ihre Bewerbung für {application.wohnung} angenommen. "
                    "Bitte prüfen und unterschreiben Sie den Mietvertrag im Anhang. "
                    "Laden Sie den unterschriebenen Vertrag als PDF in Ihrer Hauptbewerbung hoch."
                )
                link_label = "Bewerbungsstatus öffnen"
                message = EmailMessage(
                    subject="Ihr Mietvertrag bei STE Immobilien eGbR",
                    body=f"{body}\n\n{link_label}: {status_url}",
                    to=[recipient],
                )
                message.attach(
                    "Mietvertrag.pdf", form.cleaned_data["contract"].read(), "application/pdf"
                )
                sent = message.send()
            except (OSError, ValidationError, ValueError):
                pass

        if sent:
            kind = ApplicationReviewEvent.Kind.CONTRACT_SENT
            messages.success(request, "Der Mietvertrag wurde zum Versand übergeben.")
        else:
            kind = ApplicationReviewEvent.Kind.CONTRACT_FAILED
            messages.error(request, failure_message)
        ApplicationReviewEvent.objects.create(application=application, actor=actor, kind=kind)
        return detail


def _lock_viewing_application(application_id):
    initial = get_object_or_404(Bewerbung, pk=application_id)
    unit = Wohnung.objects.select_for_update().get(pk=initial.wohnung_id)
    lock_application_notifications(application_id)
    application = (
        Bewerbung.objects.select_for_update(of=("self",))
        .select_related("person", "wohnung")
        .get(pk=application_id)
    )
    application.wohnung = unit
    return application


@never_cache
@employee_required
def employee_contract_return_record(request, application_id):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    detail = redirect(
        "wohnungsverwaltung:employee_application_detail", application_id=application_id
    )
    with transaction.atomic():
        application = _lock_viewing_application(application_id)
        actor = _current_employee_for_contract_action(request)
        if application.contract_progress == ApplicationReviewEvent.Kind.CONTRACT_RETURN_RECORDED:
            messages.info(request, "Der Vertragsrücklauf wurde bereits erfasst.")
            return detail
        if not _can_upload_returned_contract(application):
            messages.error(
                request, "Ein Rücklauf kann erst nach dem Vertragsversand erfasst werden."
            )
            return detail

        event = application.review_events.create(
            kind=ApplicationReviewEvent.Kind.CONTRACT_RETURN_RECORDED,
            actor=actor,
        )
        queue_decision_notification(
            "contract_return_recorded",
            application.pk,
            event.pk,
            origin=request.build_absolute_uri("/"),
        )
        messages.success(request, "Vertragsrücklauf erfasst.")
    return detail


@never_cache
@employee_required
def employee_rental_complete(request, application_id):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    application = get_object_or_404(Bewerbung, pk=application_id)
    detail = redirect(
        "wohnungsverwaltung:employee_application_detail", application_id=application_id
    )
    if Rental.objects.filter(application=application).exists():
        messages.info(request, "Diese Vermietung ist bereits abgeschlossen.")
        return detail
    if not application.acceptance_eligible or application.accepted_at is None:
        messages.error(request, "Der Abschluss ist nur für eine angenommene Bewerbung möglich.")
        return detail

    form = RentalCompletionForm(
        request.POST, request.FILES, application=application, auto_id="id_rental_%s"
    )
    if not form.is_valid():
        return _employee_application_detail_response(
            request, application_id, status=400, rental_form=form
        )
    uploaded_contract = form.cleaned_data["contract"]

    with transaction.atomic():
        application = _lock_viewing_application(application_id)
        actor = _current_employee_for_contract_action(request)
        if Rental.objects.filter(application=application).exists():
            messages.info(request, "Diese Vermietung ist bereits abgeschlossen.")
            return detail
        if not application.acceptance_eligible or application.accepted_at is None:
            messages.error(request, "Der Abschluss ist nur für eine angenommene Bewerbung möglich.")
            return detail
        if Rental.objects.filter(wohnung=application.wohnung).exists():
            messages.error(
                request, "Für diese Wohnung wurde bereits eine Vermietung abgeschlossen."
            )
            return detail

        account = (
            get_user_model()
            .objects.select_for_update()
            .filter(pk=application.person.user_id, is_active=True)
            .first()
        )
        person = Person.objects.select_for_update().get(pk=application.person_id)
        if (
            account is None
            or person.user_id != account.pk
            or form.cleaned_data["account"] != account.pk
        ):
            messages.error(request, "Das angezeigte Benutzerkonto ist nicht mehr gültig.")
            return detail
        if form.cleaned_data["assignment_confirmation"] != form.assignment_payload(
            application, person.user_id
        ):
            return _employee_application_detail_response(
                request,
                application_id,
                status=409,
                rental_notice=(
                    "Das Benutzerkonto oder die Wohnung hat sich geändert. Es wurde keine "
                    "Vermietung abgeschlossen. Bitte prüfen Sie die angezeigte Zuordnung erneut "
                    "und wählen Sie den Mietvertrag nochmals aus."
                ),
            )
        if person.wohnung_id != application.wohnung_id and (
            person.wohnung_id is not None
            or person.protokolle.exclude(status=ProtokollStatus.SIGNED).exists()
        ):
            messages.error(request, "Bitte klären Sie zuerst die bestehende Wohnungszuordnung.")
            return detail

        if uploaded_contract is None:
            returned = ReturnedRentalContract.objects.filter(application=application).first()
            if returned is None:
                messages.error(request, "Bitte wählen Sie den Mietvertrag für den Abschluss aus.")
                return detail
            contract = returned.pdf
        else:
            contract = uploaded_contract.read()

        rental = Rental.objects.create(
            application=application,
            wohnung=application.wohnung,
            tenant=account,
            contract_pdf=contract,
        )
        person.wohnung = application.wohnung
        person.save(update_fields=["wohnung", "updated_at"])
        application.wohnung.status = WohnungStatus.TAKEN
        application.wohnung.save(update_fields=["status", "updated_at"])
        account.groups.add(Group.objects.get(name=ROLE_TENANT))
        affected = Bewerbung.objects.filter(
            wohnung_id=application.wohnung_id,
            status=BewerbungStatus.OPEN,
            interest_withdrawn_at__isnull=True,
        ).exclude(pk=application.pk)
        for other_id in affected.order_by("pk").values_list("pk", flat=True):
            lock_application_notifications(other_id)
        for other in (
            affected.select_for_update(of=("self",)).select_related("person").order_by("pk")
        ):
            other.status = BewerbungStatus.DECLINED
            other.save(update_fields=["status", "updated_at"])
            reason = "Die Wohnung wurde anderweitig vermietet."
            rejection = other.review_events.create(
                actor=actor,
                kind=ApplicationReviewEvent.Kind.UNIT_RENTED_DECLINED,
                to_value=BewerbungStatus.DECLINED,
                reason=reason,
            )
            cancel_open_viewings(other.pk, reason=reason, actor=actor)
            queue_decision_notification(
                "application_rejected",
                other.pk,
                rejection.pk,
                other.person.user_id,
                origin=request.build_absolute_uri("/"),
            )
        queue_decision_notification(
            "rental_completed",
            application.pk,
            rental.pk,
            account.pk,
            origin=request.build_absolute_uri("/"),
        )

    messages.success(request, "Vermietung abgeschlossen. Der Mietvertrag ist im Konto verfügbar.")
    return detail


@never_cache
@tenant_required
def tenant_rental_contract(request, application_id):
    if request.method not in {"GET", "HEAD"}:
        return HttpResponseNotAllowed(["GET", "HEAD"])
    rental = get_object_or_404(
        Rental.objects.for_tenant(request.user), application_id=application_id
    )
    response = FileResponse(
        BytesIO(rental.contract_pdf),
        as_attachment=True,
        filename="Mietvertrag.pdf",
        content_type="application/pdf",
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@never_cache
@employee_required
def employee_viewing_create(request, application_id):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    form = ViewingAppointmentForm(request.POST, auto_id="id_viewing_create_%s")
    with transaction.atomic():
        application = _lock_viewing_application(application_id)
        # Acquiring the locks may take long enough for a future start to pass.
        if not form.is_valid():
            return _employee_application_detail_response(
                request, application_id, viewing_form=form, status=400
            )
        error = viewing_eligibility_error(application)
        if application.viewings.filter(status__in=("planned", "confirmed")).exists():
            error = "Für diese Bewerbung besteht bereits ein offener Termin."
        if error:
            messages.error(request, error)
        else:
            historical = form.cleaned_data["action"] == "record"
            appointment = ViewingAppointment.objects.create(
                application=application,
                starts_at=form.cleaned_data["starts_at"],
                ends_at=form.cleaned_data["ends_at"],
                status="completed" if historical else "planned",
            )
            record_viewing_event(
                appointment,
                actor=request.user,
                kind="recorded" if historical else "created",
                reason=form.cleaned_data["reason"],
                notify=not historical,
                notification_url=request.build_absolute_uri(
                    reverse("wohnungsverwaltung:pre_application_list")
                ),
            )
            messages.success(
                request,
                "Die Besichtigung wurde gespeichert. Den Versandstatus sehen Sie am Termin.",
            )
    return redirect("wohnungsverwaltung:employee_application_detail", application_id=application_id)


@never_cache
@employee_required
def employee_viewing_update(request, application_id, appointment_id):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    with transaction.atomic():
        application = _lock_viewing_application(application_id)
        appointment = get_object_or_404(
            ViewingAppointment.objects.select_for_update(),
            pk=appointment_id,
            application=application,
        )
        if request.POST.get("action") == "reschedule":
            form = ViewingAppointmentForm(
                request.POST, appointment=appointment, auto_id=f"id_viewing_{appointment.pk}_%s"
            )
        else:
            form = ViewingActionForm(request.POST)
        if not form.is_valid():
            if request.POST.get("action") == "reschedule":
                return _employee_application_detail_response(
                    request, application_id, editing_form=(appointment.pk, form), status=400
                )
            messages.error(
                request, "Bitte wählen Sie eine gültige Aktion und begründen Sie eine Absage."
            )
        elif form.cleaned_data["version"] != appointment.version:
            messages.warning(
                request,
                "Der Termin wurde zwischenzeitlich geändert. "
                "Bitte laden Sie den aktuellen Stand und prüfen Sie ihn erneut.",
            )
        elif not appointment.is_open:
            messages.error(
                request, "Abgeschlossene Termine können nicht erneut geöffnet oder geändert werden."
            )
        else:
            action = form.cleaned_data["action"]
            error = ""
            before = appointment.snapshot()
            notify = action in ("reschedule", "cancel")
            if action == "reschedule":
                error = viewing_eligibility_error(application)
                if not error:
                    if (
                        appointment.starts_at == form.cleaned_data["starts_at"]
                        and appointment.ends_at == form.cleaned_data["ends_at"]
                    ):
                        error = "Die Terminzeiten wurden nicht geändert."
                    else:
                        appointment.starts_at = form.cleaned_data["starts_at"]
                        appointment.ends_at = form.cleaned_data["ends_at"]
                        appointment.status = "planned"
            elif action == "cancel":
                appointment.status = "cancelled"
            elif action in ("complete", "no_show"):
                if not appointment.can_record_result:
                    error = "Das Ergebnis kann erst nach Terminende erfasst werden."
                else:
                    appointment.status = "completed" if action == "complete" else "no_show"
            else:
                error = "Diese Aktion steht Mitarbeitern nicht zur Verfügung."
            if error:
                messages.error(request, error)
            else:
                appointment.version += 1
                appointment.save(
                    update_fields=("starts_at", "ends_at", "status", "version", "updated_at")
                )
                record_viewing_event(
                    appointment,
                    actor=request.user,
                    kind="rescheduled" if action == "reschedule" else "status_changed",
                    reason=form.cleaned_data["reason"],
                    before=before,
                    notify=notify,
                    notification_url=request.build_absolute_uri(
                        reverse("wohnungsverwaltung:pre_application_list")
                    ),
                )
                messages.success(request, "Die Besichtigung wurde aktualisiert.")
    return redirect("wohnungsverwaltung:employee_application_detail", application_id=application_id)


@never_cache
@applicant_required
def applicant_viewing_response(request, application_id, appointment_id):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    with transaction.atomic():
        lock_application_notifications(application_id)
        application = get_object_or_404(
            Bewerbung.objects.select_for_update(),
            pk=application_id,
            person=_applicant_for_user(request),
        )
        appointment = get_object_or_404(
            ViewingAppointment.objects.select_for_update(),
            pk=appointment_id,
            application=application,
        )
        form = ViewingActionForm(request.POST)
        if not form.is_valid() or form.cleaned_data["action"] not in ("confirm", "decline"):
            messages.error(request, "Bitte wählen Sie eine gültige Rückmeldung.")
        elif form.cleaned_data["version"] != appointment.version:
            messages.warning(
                request,
                "Der Termin wurde zwischenzeitlich geändert. Bitte prüfen Sie den aktuellen Stand.",
            )
        elif (
            application.status != BewerbungStatus.OPEN
            or application.interest_withdrawn_at
            or not appointment.can_respond
        ):
            messages.error(request, "Für diesen Termin ist keine Rückmeldung mehr möglich.")
        elif form.cleaned_data["action"] == "confirm" and appointment.status != "planned":
            messages.info(request, "Dieser Termin wurde bereits bestätigt.")
        else:
            before = appointment.snapshot()
            appointment.status = (
                "confirmed" if form.cleaned_data["action"] == "confirm" else "applicant_declined"
            )
            appointment.version += 1
            appointment.save(update_fields=("status", "version", "updated_at"))
            event = record_viewing_event(
                appointment,
                actor=request.user,
                kind="status_changed",
                before=before,
                notification_url=request.build_absolute_uri(
                    reverse("wohnungsverwaltung:employee_application_detail", args=[application.pk])
                ),
            )
            queue_viewing_notifications(event, response=True)
            if form.cleaned_data["action"] == "decline":
                message = (
                    "Ihre Terminzusage wurde zurückgezogen. Ihre Bewerbung bleibt aktiv."
                    if before["status"] == "confirmed"
                    else "Der Termin wurde abgesagt. Ihre Bewerbung bleibt aktiv."
                )
            else:
                message = "Ihre Terminzusage wurde gespeichert."
            messages.success(request, message)
    return redirect("wohnungsverwaltung:pre_application_list")


@never_cache
@applicant_required
def applicant_viewing_proposal(request, application_id, appointment_id):
    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])
    with transaction.atomic():
        lock_application_notifications(application_id)
        application = get_object_or_404(
            Bewerbung.objects.select_for_update(),
            pk=application_id,
            person=_applicant_for_user(request),
        )
        appointment = get_object_or_404(
            ViewingAppointment.objects.select_for_update(),
            pk=appointment_id,
            application=application,
        )
        if not appointment.can_propose:
            messages.error(request, "Für diesen Termin ist kein Alternativvorschlag mehr möglich.")
            return redirect("wohnungsverwaltung:pre_application_list")
        form = ViewingProposalForm(
            request.POST if request.method == "POST" else None, appointment=appointment
        )
        if request.method == "POST" and form.is_valid():
            if form.cleaned_data["version"] != appointment.version:
                form.add_error(
                    None,
                    "Der Termin wurde zwischenzeitlich geändert. "
                    "Bitte laden Sie den aktuellen Stand erneut.",
                )
            elif form.cleaned_data["proposed_start"] == appointment.proposed_start:
                messages.info(request, "Dieser Alternativtermin ist bereits gespeichert.")
                return redirect("wohnungsverwaltung:pre_application_list")
            else:
                before = appointment.snapshot()
                appointment.proposed_start = form.cleaned_data["proposed_start"]
                appointment.version += 1
                appointment.save(update_fields=("proposed_start", "version", "updated_at"))
                record_viewing_event(
                    appointment,
                    actor=request.user,
                    kind="proposal_changed",
                    before=before,
                    notify=True,
                    notification_url=request.build_absolute_uri(
                        reverse(
                            "wohnungsverwaltung:employee_application_detail", args=[application.pk]
                        )
                    ),
                )
                messages.success(
                    request,
                    "Ihr Alternativtermin wurde gespeichert. Erst die Terminplanung "
                    "durch die Verwaltung macht daraus einen verbindlichen Termin.",
                )
                return redirect("wohnungsverwaltung:pre_application_list")
        return render(
            request,
            "wohnungsverwaltung/viewing_proposal_form.html",
            {
                "application": application,
                "appointment": appointment,
                "form": form,
            },
            status=400 if request.method == "POST" else 200,
        )


@never_cache
@employee_required
def employee_viewing_resend(request, application_id, appointment_id):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    appointment = get_object_or_404(
        ViewingAppointment.objects.select_related("application"),
        pk=appointment_id,
        application_id=application_id,
    )
    try:
        event_id = UUID(request.POST.get("event", ""))
    except (ValueError, TypeError):
        messages.error(request, "Bitte wählen Sie die aktuelle Benachrichtigung.")
    else:
        event = get_object_or_404(ViewingAppointmentEvent, pk=event_id, appointment=appointment)
        if event.notification_status == "suppressed":
            messages.info(request, "Die Terminbenachrichtigung wurde unterdrückt.")
        elif event.notification_status == "sent":
            messages.info(request, "Die Terminbenachrichtigung ist bereits versendet.")
        elif event.notification_status not in ("pending", "failed") or not notification_is_current(
            event, appointment
        ):
            messages.error(
                request,
                "Diese Benachrichtigung ist überholt und kann nicht erneut gesendet werden.",
            )
        elif send_viewing_notification(event.pk, actor=request.user):
            messages.success(request, "Die Terminbenachrichtigung wurde versendet.")
        else:
            event.refresh_from_db()
            if event.notification_status == "suppressed":
                messages.info(request, "Die Terminbenachrichtigung wurde unterdrückt.")
                return redirect(
                    "wohnungsverwaltung:employee_application_detail", application_id=application_id
                )
            messages.error(
                request,
                "Die Terminbenachrichtigung konnte nicht versendet werden. "
                "Bitte prüfen Sie den aktuellen Versandstatus.",
            )
    return redirect("wohnungsverwaltung:employee_application_detail", application_id=application_id)


@employee_required
def employee_application_priority_update(
    request: HttpRequest,
    application_id: UUID,
) -> HttpResponse:
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    application = get_object_or_404(Bewerbung, pk=application_id)
    form = ApplicationPriorityForm(request.POST)
    if form.is_valid():
        new_priority = int(form.cleaned_data["priority"])
        with transaction.atomic():
            lock_application_notifications(application_id)
            application = Bewerbung.objects.select_for_update().get(pk=application.pk)
            old_priority = application.review_priority
            if new_priority != old_priority or form.cleaned_data["reason"]:
                application.review_priority = new_priority
                application.review_priority_reason = form.cleaned_data["reason"]
                application.save(
                    update_fields=("review_priority", "review_priority_reason", "updated_at")
                )
                ApplicationReviewEvent.objects.create(
                    application=application,
                    actor=request.user,
                    kind=ApplicationReviewEvent.Kind.PRIORITY_CHANGED,
                    from_value=str(old_priority),
                    to_value=str(new_priority),
                    reason=form.cleaned_data["reason"],
                )
        messages.success(request, "Die Priorität der Bewerbung wurde gespeichert.")
    else:
        messages.error(request, "Bitte geben Sie eine Priorität und eine Begründung an.")
    return redirect("wohnungsverwaltung:employee_application_detail", application_id=application_id)


@employee_required
def employee_application_suitability_approve(
    request: HttpRequest,
    application_id: UUID,
) -> HttpResponse:
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    application = get_object_or_404(Bewerbung.objects.select_related("wohnung"), pk=application_id)
    form = EligibilityApprovalForm(request.POST)
    if form.is_valid():
        with transaction.atomic():
            unit = Wohnung.objects.select_for_update().get(pk=application.wohnung_id)
            application = (
                Bewerbung.objects.select_for_update()
                .select_related("wohnung")
                .get(pk=application.pk)
            )
            application.wohnung = unit
            if (
                application.status != BewerbungStatus.OPEN
                or application.interest_withdrawn_at is not None
            ):
                messages.info(
                    request,
                    "Für eine nicht mehr aktive Bewerbung ist keine Einzelfallfreigabe möglich.",
                )
            elif not application.suitability_review_flags:
                messages.info(request, "Für diese Bewerbung ist keine Einzelfallfreigabe nötig.")
            elif ApplicationReviewEvent.objects.filter(
                application=application,
                kind=ApplicationReviewEvent.Kind.ELIGIBILITY_APPROVED,
                requirements_version=application.wohnung.requirements_version,
            ).exists():
                messages.info(request, "Diese Bewerbung ist bereits freigegeben.")
            else:
                ApplicationReviewEvent.objects.create(
                    application=application,
                    actor=request.user,
                    kind=ApplicationReviewEvent.Kind.ELIGIBILITY_APPROVED,
                    to_value="approved",
                    reason=form.cleaned_data["reason"],
                    requirements_version=application.wohnung.requirements_version,
                )
                messages.success(request, "Die Einzelfallfreigabe wurde dokumentiert.")
    else:
        messages.error(request, "Bitte begründen Sie die Einzelfallfreigabe.")
    return redirect("wohnungsverwaltung:employee_application_detail", application_id=application_id)


@transaction.atomic
def _send_application_invitation(application: Bewerbung, actor, base_url: str) -> str:
    # Related rows read by a join can predate the end of a lock wait.
    application = Bewerbung.objects.select_for_update().get(pk=application.pk)
    if (
        not application.main_application_unlocked
        or application.submitted_at is not None
        or application.status != BewerbungStatus.OPEN
        or application.interest_withdrawn_at is not None
    ):
        return "obsolete"
    kinds = ApplicationReviewEvent.Kind
    if application.review_events.filter(kind=kinds.INVITATION_SENT).exists():
        return "sent"
    if application.review_events.filter(kind=kinds.INVITATION_SUPPRESSED).exists():
        return "suppressed"
    account = application.person.user
    if not mail_allowed(account, "main_application_invited"):
        ApplicationReviewEvent.objects.create(
            application=application,
            actor=actor,
            kind=kinds.INVITATION_SUPPRESSED,
            to_value="suppressed",
        )
        return "suppressed"
    recipient = account.email
    detail_url = reverse("wohnungsverwaltung:main_application_status", args=[application.pk])
    subject = "Ihre Hauptbewerbung bei STE Immobilien eGbR"
    body = (
        f"Guten Tag {application.person.vorname} {application.person.nachname},\n\n"
        f"Sie können nun Ihre Bewerbung für {application.wohnung} im geschützten Bereich "
        "vervollständigen.\n\n"
        f"Zur Hauptbewerbung: {base_url}{detail_url}\n"
    )
    try:
        sent = send_repliable_mail(subject, body, [recipient])
    except Exception:
        sent = 0
    kind = (
        ApplicationReviewEvent.Kind.INVITATION_SENT
        if sent
        else ApplicationReviewEvent.Kind.INVITATION_FAILED
    )
    ApplicationReviewEvent.objects.create(
        application=application,
        actor=actor,
        kind=kind,
        to_value="sent" if sent else "failed",
    )
    return "sent" if sent else "failed"


@employee_required
def employee_application_invite(request: HttpRequest, application_id: UUID) -> HttpResponse:
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    application = get_object_or_404(
        Bewerbung.objects.select_related("person", "wohnung"), pk=application_id
    )
    form = MainApplicationInvitationForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Bitte bestätigen und begründen Sie die positive Entscheidung.")
        return redirect(
            "wohnungsverwaltung:employee_application_detail", application_id=application_id
        )

    invite = False
    with transaction.atomic():
        unit = Wohnung.objects.select_for_update().get(pk=application.wohnung_id)
        lock_application_notifications(application_id)
        application = (
            Bewerbung.objects.select_for_update()
            .select_related("person", "wohnung")
            .get(pk=application.pk)
        )
        application.wohnung = unit
        current_approval = ApplicationReviewEvent.objects.filter(
            application=application,
            kind=ApplicationReviewEvent.Kind.ELIGIBILITY_APPROVED,
            requirements_version=application.wohnung.requirements_version,
        ).exists()
        if application.status != BewerbungStatus.OPEN or application.interest_withdrawn_at:
            messages.error(
                request, "Diese Bewerbung ist nicht mehr aktiv und kann nicht eingeladen werden."
            )
        elif application.submitted_at is not None:
            messages.info(request, "Die Hauptbewerbung wurde bereits eingereicht.")
        elif (
            not application.main_application_unlocked
            and not application.viewings.filter(status="completed").exists()
        ):
            messages.error(
                request, "Bitte dokumentieren Sie zuerst eine durchgeführte Besichtigung."
            )
        elif application.suitability_review_flags and not current_approval:
            messages.error(request, "Bitte prüfen Sie zuerst die Abweichungen zur Wohnung.")
        elif application.main_application_unlocked:
            messages.info(
                request,
                "Die Hauptbewerbung ist bereits freigeschaltet. "
                "Sie können die E-Mail erneut senden.",
            )
        else:
            application.main_application_unlocked = True
            application.save(update_fields=("main_application_unlocked", "updated_at"))
            ApplicationReviewEvent.objects.create(
                application=application,
                actor=request.user,
                kind=ApplicationReviewEvent.Kind.MAIN_UNLOCKED,
                to_value="unlocked",
                reason=form.cleaned_data["reason"],
                requirements_version=application.wohnung.requirements_version,
            )
            invite = True
    if invite:
        sent = _send_application_invitation(
            application, request.user, request.build_absolute_uri("/").rstrip("/")
        )
        if sent == "suppressed":
            messages.info(
                request, "Die Hauptbewerbung wurde freigeschaltet. Die Einladung wurde unterdrückt."
            )
        elif sent == "obsolete":
            messages.info(request, "Die Freischaltung ist nicht mehr aktuell.")
        elif sent == "sent":
            messages.success(
                request, "Die Hauptbewerbung wurde freigeschaltet und die Einladung versendet."
            )
        else:
            messages.error(
                request,
                "Die Hauptbewerbung ist freigeschaltet, aber die E-Mail konnte nicht "
                "versendet werden. Sie können den Versand erneut anstoßen.",
            )
    return redirect("wohnungsverwaltung:employee_application_detail", application_id=application_id)


@employee_required
def employee_application_invitation_resend(
    request: HttpRequest,
    application_id: UUID,
) -> HttpResponse:
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    application = get_object_or_404(
        Bewerbung.objects.select_related("person", "wohnung"), pk=application_id
    )
    if (
        not application.main_application_unlocked
        or application.submitted_at is not None
        or application.status != BewerbungStatus.OPEN
        or application.interest_withdrawn_at is not None
    ):
        messages.error(request, "Für diese Bewerbung kann keine Einladung versendet werden.")
        return redirect(
            "wohnungsverwaltung:employee_application_detail", application_id=application_id
        )
    status = _send_application_invitation(
        application, request.user, request.build_absolute_uri("/").rstrip("/")
    )
    if status == "sent":
        messages.success(request, "Die Einladung ist als versendet vermerkt.")
    elif status == "suppressed":
        messages.info(request, "Der Einladungsversand wurde unterdrückt.")
    elif status == "obsolete":
        messages.info(request, "Die Einladung ist überholt.")
    else:
        messages.error(
            request, "Die E-Mail konnte nicht versendet werden. Bitte versuchen Sie es erneut."
        )
    return redirect("wohnungsverwaltung:employee_application_detail", application_id=application_id)


def _application_document_response(proof_file, download_label: str) -> FileResponse:
    try:
        stream = proof_file.open("rb")
        header = stream.read(8)
        # Upload validation already checks the full file. Here the signature only
        # selects the download extension, including for older private proofs.
        if header.startswith(b"%PDF-"):
            extension = "pdf"
        elif header.startswith(b"\x89PNG\r\n\x1a\n"):
            extension = "png"
        else:
            raise Http404("Der gespeicherte Nachweis hat ein ungültiges Dateiformat.")
        stream.seek(0)
        # Keep this descriptor open: removing the path concurrently must not
        # force a second open between checking and streaming the document.
        response = FileResponse(
            stream,
            as_attachment=True,
            filename=f"{download_label}.{extension}",
            content_type="application/octet-stream",
        )
    except (OSError, ValueError) as error:
        proof_file.close()
        raise Http404("Der gespeicherte Nachweis kann nicht geöffnet werden.") from error
    except Exception:
        proof_file.close()
        raise

    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@employee_required
def employee_application_document(
    request: HttpRequest,
    application_id: UUID,
    document_type: str,
) -> HttpResponse:
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    document_labels = {
        "income_proof": ("Gehaltsnachweise", "Gehaltsnachweis"),
        "identity_proof": ("Identitätsnachweis", "Identitaetsnachweis"),
        "credit_report_proof": ("SCHUFA-Unterlage", "SCHUFA-Unterlage"),
    }
    if document_type not in document_labels:
        raise Http404("Dieser Nachweis existiert nicht.")

    application = get_object_or_404(
        Bewerbung.objects.filter(submitted_at__isnull=False),
        pk=application_id,
    )
    proof = getattr(application, document_type)
    if not proof:
        raise Http404("Dieser Nachweis wurde noch nicht hochgeladen.")

    return _application_document_response(proof, document_labels[document_type][1])


@employee_required
def employee_application_proof_download(
    request: HttpRequest,
    application_id: UUID,
    proof_id: UUID,
) -> HttpResponse:
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    proof = get_object_or_404(
        ApplicationProof.objects.filter(
            application__pk=application_id,
            application__submitted_at__isnull=False,
        ),
        pk=proof_id,
    )
    download_labels = {
        ApplicationProofCategory.INCOME: "Gehaltsnachweis",
        ApplicationProofCategory.IDENTITY: "Identitaetsnachweis",
        ApplicationProofCategory.CREDIT_REPORT: "SCHUFA-Unterlage",
    }
    return _application_document_response(proof.file, download_labels[proof.category])


@applicant_required
def applicant_application_document(
    request: HttpRequest,
    application_id: UUID,
    document_type: str,
) -> HttpResponse:
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    applicant = _applicant_for_user(request)
    application = get_object_or_404(
        Bewerbung.objects.filter(
            person=applicant,
            status=BewerbungStatus.OPEN,
            interest_withdrawn_at__isnull=True,
            main_application_unlocked=True,
        ),
        pk=application_id,
    )
    document_labels = {
        "income_proof": ("Gehaltsnachweise", "Gehaltsnachweis"),
        "identity_proof": ("Identitätsnachweis", "Identitaetsnachweis"),
        "credit_report_proof": ("SCHUFA-Unterlage", "SCHUFA-Unterlage"),
    }
    if document_type not in document_labels:
        raise Http404("Dieser Nachweis existiert nicht.")

    proof_file = getattr(application, document_type)
    if not proof_file:
        raise Http404("Dieser Nachweis wurde nicht hochgeladen.")

    return _application_document_response(proof_file, document_labels[document_type][1])


@applicant_required
def applicant_application_proof_download(
    request: HttpRequest,
    application_id: UUID,
    proof_id: UUID,
) -> HttpResponse:
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    applicant = _applicant_for_user(request)
    application = get_object_or_404(
        Bewerbung.objects.filter(
            person=applicant,
            status=BewerbungStatus.OPEN,
            interest_withdrawn_at__isnull=True,
            main_application_unlocked=True,
        ),
        pk=application_id,
    )
    proof = get_object_or_404(application.proof_files.all(), pk=proof_id)
    download_labels = {
        ApplicationProofCategory.INCOME: "Gehaltsnachweis",
        ApplicationProofCategory.IDENTITY: "Identitaetsnachweis",
        ApplicationProofCategory.CREDIT_REPORT: "SCHUFA-Unterlage",
    }
    return _application_document_response(proof.file, download_labels[proof.category])


@applicant_required
def application_withdraw(request: HttpRequest, application_id: UUID) -> HttpResponse:
    if request.method not in {"GET", "POST"}:
        return HttpResponseNotAllowed(["GET", "POST"])

    applicant = _applicant_for_user(request)
    eligible_applications = Bewerbung.objects.filter(
        person=applicant,
        status=BewerbungStatus.OPEN,
        interest_withdrawn_at__isnull=True,
        main_application_unlocked=True,
    )

    if request.method == "GET":
        application = get_object_or_404(
            eligible_applications.select_related("wohnung"),
            pk=application_id,
        )
        if Rental.objects.filter(application=application).exists():
            raise Http404("Eine abgeschlossene Vermietung kann nicht zurückgezogen werden.")
        return render(
            request,
            "wohnungsverwaltung/application_withdraw_confirm.html",
            {"application": application},
        )

    with transaction.atomic():
        lock_application_notifications(application_id)
        application = get_object_or_404(
            eligible_applications.select_for_update(),
            pk=application_id,
        )
        # Completion takes the same application lock. Query the rental afterwards
        # so a completion committed while this request waited is also visible.
        if Rental.objects.filter(application=application).exists():
            raise Http404("Eine abgeschlossene Vermietung kann nicht zurückgezogen werden.")
        if application.assigned_on_acceptance:
            person = Person.objects.select_for_update().get(pk=application.person_id)
            if (
                person.wohnung_id == application.wohnung_id
                and not person.protokolle.filter(
                    wohnung_id=application.wohnung_id,
                    status__in=(ProtokollStatus.OPEN, ProtokollStatus.BLOCKED),
                ).exists()
            ):
                person.wohnung = None
                person.save(update_fields=["wohnung", "updated_at"])
            application.assigned_on_acceptance = False
        application.interest_withdrawn_at = timezone.now()
        application.save(
            update_fields=["interest_withdrawn_at", "assigned_on_acceptance", "updated_at"]
        )
        queue_decision_notification(
            "application_withdrawn",
            application.pk,
            application.interest_withdrawn_at,
            origin=request.build_absolute_uri("/"),
        )
        cancel_open_viewings(
            application.pk, reason="Bewerber hat die Bewerbung zurückgezogen", actor=request.user
        )

    messages.success(request, "Ihr Interesse an dieser Bewerbung wurde zurückgezogen.")
    return redirect("wohnungsverwaltung:pre_application_list")


def _draft_session_key(request: HttpRequest) -> str:
    if not request.session.session_key:
        request.session.create()
    return request.session.session_key


def _draft_storage_key(request: HttpRequest, draft_scope: str) -> str:
    namespace = salted_hmac(
        "wohnungsverwaltung.handover_draft", _draft_session_key(request)
    ).hexdigest()
    return f"handover-protocol-draft:{namespace}:{draft_scope}"


def _protocol_id_from_draft_scope(draft_scope: str) -> UUID | None:
    if not draft_scope.startswith("edit:"):
        return None
    try:
        return UUID(draft_scope.removeprefix("edit:"))
    except ValueError:
        return None


def _is_valid_draft_scope(draft_scope: str) -> bool:
    if draft_scope == "create":
        return True
    protocol_id = _protocol_id_from_draft_scope(draft_scope)
    return (
        protocol_id is not None
        and Protokoll.objects.filter(pk=protocol_id, status=ProtokollStatus.OPEN).exists()
    )


def _draft_for_form(request: HttpRequest, draft_scope: str) -> ProtokollEntwurf | None:
    drafts = ProtokollEntwurf.objects.filter(
        sitzungsschluessel=_draft_session_key(request),
        entwurfsbereich=draft_scope,
    )
    requested_draft_id = request.GET.get("draft")
    if requested_draft_id:
        try:
            return drafts.filter(pk=UUID(requested_draft_id)).first()
        except ValueError:
            return None
    return drafts.order_by("-updated_at").first()


def _draft_form_context(draft: ProtokollEntwurf | None) -> dict[str, object]:
    if draft is None:
        return {"server_draft": None, "server_draft_delete_url": ""}
    return {
        "server_draft": draft.daten,
        "server_draft_delete_url": reverse(
            "wohnungsverwaltung:handover_protocol_draft_delete",
            kwargs={"draft_id": draft.pk},
        ),
    }


def _delete_draft(request: HttpRequest, draft_scope: str) -> None:
    ProtokollEntwurf.objects.filter(
        sitzungsschluessel=_draft_session_key(request),
        entwurfsbereich=draft_scope,
    ).delete()


def _draft_field_value(draft: ProtokollEntwurf, field_name: str) -> str:
    fields = draft.daten.get("fields", {}) if isinstance(draft.daten, dict) else {}
    field = fields.get(field_name, {}) if isinstance(fields, dict) else {}
    value = field.get("value", "") if isinstance(field, dict) else ""
    return str(value)


def _draft_overview_entries(request: HttpRequest) -> list[dict[str, object]]:
    drafts = list(
        ProtokollEntwurf.objects.filter(sitzungsschluessel=_draft_session_key(request)).order_by(
            "-updated_at"
        )
    )
    apartment_ids = []
    for draft in drafts:
        try:
            apartment_ids.append(UUID(_draft_field_value(draft, "wohnung")))
        except ValueError:
            continue
    apartments = {
        str(pk): apartment for pk, apartment in Wohnung.objects.in_bulk(apartment_ids).items()
    }
    entries: list[dict[str, object]] = []
    for draft in drafts:
        draft_scope = draft.entwurfsbereich
        if draft_scope == "create":
            continue_url = (
                f"{reverse('wohnungsverwaltung:handover_protocol_create')}?draft={draft.pk}"
            )
        else:
            protocol_id = _protocol_id_from_draft_scope(draft_scope)
            if protocol_id is None:
                continue
            edit_url = reverse(
                "wohnungsverwaltung:handover_protocol_edit",
                kwargs={"protocol_id": protocol_id},
            )
            continue_url = f"{edit_url}?draft={draft.pk}"
        handover_type = _draft_field_value(draft, "protokoll_typ")
        entries.append(
            {
                "draft": draft,
                "wohnung": apartments.get(_draft_field_value(draft, "wohnung")),
                "protokoll_typ": HANDOVER_TYPE_LABELS.get(handover_type, "Noch nicht ausgewählt"),
                "continue_url": continue_url,
            }
        )
    return entries


def _validate_draft_storage_values(payload):
    # PostgreSQL JSONB cannot store nonfinite numbers, null characters or
    # unpaired Unicode surrogates. Validate before touching an existing draft.
    json.dumps(payload, allow_nan=False, ensure_ascii=False).encode("utf-8")
    pending = [payload]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str) and "\x00" in value:
            raise ValueError("JSONB does not support null characters.")


@employee_required
def handover_protocol_draft_save(request: HttpRequest) -> JsonResponse | HttpResponse:
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if len(request.body) > DRAFT_MAXIMUM_SIZE:
        return JsonResponse({"error": "Der Entwurf ist zu groß."}, status=400)
    try:
        payload = json.loads(request.body.decode("utf-8"))
        _validate_draft_storage_values(payload)
    except (ValueError, RecursionError):
        return JsonResponse({"error": "Ungültige Entwurfsdaten."}, status=400)

    draft_scope = payload.get("scope") if isinstance(payload, dict) else None
    draft_data = payload.get("draft") if isinstance(payload, dict) else None
    if (
        not isinstance(draft_scope, str)
        or not isinstance(draft_data, dict)
        or draft_data.get("version") != 1
        or not isinstance(draft_data.get("fields"), dict)
        or not isinstance(draft_data.get("rooms"), list)
        or not isinstance(draft_data.get("keys"), list)
        or not _is_valid_draft_scope(draft_scope)
    ):
        return JsonResponse({"error": "Ungültige Entwurfsdaten."}, status=400)

    draft, _created = ProtokollEntwurf.objects.update_or_create(
        sitzungsschluessel=_draft_session_key(request),
        entwurfsbereich=draft_scope,
        defaults={"daten": draft_data},
    )
    return JsonResponse(
        {
            "delete_url": reverse(
                "wohnungsverwaltung:handover_protocol_draft_delete",
                kwargs={"draft_id": draft.pk},
            )
        }
    )


@employee_required
def handover_protocol_draft_delete(request: HttpRequest, draft_id) -> JsonResponse | HttpResponse:
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    draft = get_object_or_404(
        ProtokollEntwurf,
        pk=draft_id,
        sitzungsschluessel=_draft_session_key(request),
    )
    draft.delete()
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return JsonResponse({"deleted": True})
    messages.success(request, "Der Entwurf wurde gelöscht.")
    return redirect("wohnungsverwaltung:handover_protocol_list")


@employee_required
def handover_protocol_list(request: HttpRequest) -> HttpResponse:
    protocols = Protokoll.objects.select_related("wohnung", "person")
    apartment_choices = [
        (
            str(apartment.pk),
            f"Gebäude {apartment.gebaeudenummer}, Wohnung {apartment.display_number}",
        )
        for apartment in Wohnung.objects.filter(protokolle__isnull=False)
        .distinct()
        .order_by("gebaeudenummer", "wohnungsnummer")
    ]
    type_choices = [
        (value, HANDOVER_TYPE_LABELS.get(value, str(value)))
        for value in Protokoll.objects.order_by("protokoll_typ")
        .values_list("protokoll_typ", flat=True)
        .distinct()
    ]
    status_values = set(Protokoll.objects.values_list("status", flat=True).distinct())
    status_values.add(ProtokollStatus.OPEN)
    status_choices = [
        (value, PROTOCOL_STATUS_LABELS.get(value, str(value))) for value in sorted(status_values)
    ]
    filters = HandoverProtocolFilterForm(
        request.GET,
        wohnungen=apartment_choices,
        typen=type_choices,
        statuswerte=status_choices,
    )
    filters.is_valid()
    if filters.cleaned_data.get("wohnung"):
        protocols = protocols.filter(wohnung_id__in=filters.cleaned_data["wohnung"])
    if filters.cleaned_data.get("protokoll_typ"):
        protocols = protocols.filter(protokoll_typ__in=filters.cleaned_data["protokoll_typ"])
    if filters.cleaned_data.get("status"):
        protocols = protocols.filter(status__in=filters.cleaned_data["status"])
    if filters.cleaned_data.get("q"):
        query = filters.cleaned_data["q"]
        protocols = protocols.alias(
            participant_name=Concat("person__vorname", Value(" "), "person__nachname")
        ).filter(Q(participant_name__icontains=query) | Q(person__email__icontains=query))
    protocols = protocols.order_by("-updated_at")
    context = _table_filter_context(
        filters,
        (
            ("apartment", "Wohnung", ("wohnung",)),
            ("type", "Übergabeart", ("protokoll_typ",)),
            ("person", "Beteiligte Person", ("q",)),
            ("status", "Bearbeitungsstand", ("status",)),
        ),
    )
    context.update(
        protocols=protocols,
        draft_entries=_draft_overview_entries(request),
        filters=filters,
        protocol_inventory_exists=Protokoll.objects.exists(),
    )
    return render(request, "wohnungsverwaltung/handover_protocol_list.html", context)


def _lock_handover_person(form: HandoverProtocolForm) -> None:
    """Hold the assignment lock until the surrounding write transaction commits."""
    person = Person.objects.select_for_update().filter(pk=form.cleaned_data["person"].pk).first()
    if person is None or person.wohnung_id != form.cleaned_data["wohnung"].pk:
        raise ValidationError(
            {
                "person": "Die Wohnungszuordnung wurde zwischenzeitlich geändert. "
                "Bitte laden Sie das Formular neu und prüfen Sie die beteiligte Person."
            }
        )


@employee_required
def handover_protocol_create(request: HttpRequest) -> HttpResponse:
    draft_scope = "create"
    server_draft = _draft_for_form(request, draft_scope)
    selected_wohnung_id = (
        request.POST.get("wohnung")
        or request.GET.get("wohnung")
        or (_draft_field_value(server_draft, "wohnung") if server_draft else None)
    )
    selected_person_id = (
        request.POST.get("person")
        or request.GET.get("person")
        or (_draft_field_value(server_draft, "person") if server_draft else None)
    )
    form = HandoverProtocolForm(
        request.POST or None,
        wohnung_id=selected_wohnung_id,
        employee=request.user,
        initial={"uebergabe_zeitpunkt": request.GET["uebergabe_zeitpunkt"]}
        if "uebergabe_zeitpunkt" in request.GET
        else None,
    )
    _set_selected_person_initial(form, selected_person_id)
    can_manage_handover_photos = _can_manage_handover_photos(request)
    room_formset = InlineRoomChecklistFormSet(
        data=request.POST or None,
        files=request.FILES or None,
        prefix="rooms",
        form_kwargs={
            "wohnung_id": _valid_wohnung_id(selected_wohnung_id),
            "allow_photo_upload": can_manage_handover_photos,
        },
    )
    key_formset = HandoverKeyFormSet(
        request.POST or None,
        prefix="keys",
        initial=_key_form_initial(form.selected_wohnung) if request.method != "POST" else None,
    )
    move_in_reference = None
    if can_manage_handover_photos:
        move_in_reference = _move_in_reference_for_apartment(
            _valid_wohnung_id(selected_wohnung_id),
            before=_handover_time_for_form(form),
            person_id=_valid_person_id(selected_person_id),
        )
    if (
        request.method == "POST"
        and form.is_valid()
        and room_formset.is_valid()
        and key_formset.is_valid()
    ):
        try:
            with handover_photo_upload() as stored_photo_files:
                _lock_handover_person(form)
                protocol = form.save()
                _save_inline_protocol_entries(
                    protocol,
                    room_formset,
                    key_formset,
                    stored_photo_files,
                    removed_rooms=form.cleaned_data["removed_rooms"],
                )
                _delete_draft(request, draft_scope)
        except ValidationError as error:
            form.add_error(None, error)
        except (HandoverPhotoStorageError, DatabaseError) as error:
            logger.error("Protocol creation failed (%s).", type(error).__name__)
            form.add_error(None, PHOTO_SAVE_ERROR)
        else:
            request.session["handover_protocol_draft_key_to_clear"] = _draft_storage_key(
                request, draft_scope
            )
            messages.success(request, "Das Übergabeprotokoll wurde angelegt.")
            return redirect("wohnungsverwaltung:handover_protocol_detail", protocol_id=protocol.pk)

    return render(
        request,
        "wohnungsverwaltung/handover_protocol_form.html",
        {
            "form": form,
            "page_title": "Übergabeprotokoll anlegen",
            "submit_label": "Protokoll anlegen",
            "room_formset": room_formset,
            "room_form_groups": _room_form_groups(
                room_formset, request.POST.getlist("removed_rooms")
            ),
            "key_formset": key_formset,
            "move_in_reference": move_in_reference,
            "meter_comparison_rows": _meter_comparison_rows(form, move_in_reference),
            "can_manage_handover_photos": can_manage_handover_photos,
            **_move_in_reference_context(move_in_reference),
            "draft_scope": draft_scope,
            "draft_storage_key": _draft_storage_key(request, draft_scope),
            **_draft_form_context(server_draft),
        },
    )


def _archived_assignment_label(protocol, label):
    if protocol.status != ProtokollStatus.SIGNED or not isinstance(protocol.export_snapshot, dict):
        return ""
    sections = protocol.export_snapshot.get("sections")
    if not isinstance(sections, list):
        return ""
    for section in sections:
        if not isinstance(section, dict) or section.get("title") != "Zuordnung":
            continue
        rows = section.get("rows")
        if not isinstance(rows, list):
            continue
        for row in rows:
            if (
                isinstance(row, list)
                and len(row) == 2
                and row[0] == label
                and isinstance(row[1], str)
                and row[1].strip()
            ):
                return row[1]
    return ""


def _archived_tenant_name(protocol):
    if protocol.status != ProtokollStatus.SIGNED or not isinstance(protocol.export_snapshot, dict):
        return ""
    name = protocol.export_snapshot.get("tenant")
    if isinstance(name, str) and name.strip():
        return name
    return _archived_assignment_label(protocol, "Mieter")


@employee_required
def handover_protocol_detail(request: HttpRequest, protocol_id) -> HttpResponse:
    protocol = get_object_or_404(
        Protokoll.objects.select_related("wohnung", "person").prefetch_related(
            "protokoll_schluessel",
            "raeume__raum_merkmale__merkmal",
            "raeume__raum_merkmale__fotos",
        ),
        pk=protocol_id,
    )
    can_manage_handover_photos = _can_manage_handover_photos(request)
    move_in_reference = None
    if can_manage_handover_photos:
        move_in_reference = _attach_move_in_photo_references(protocol, protocol.raeume.all())
    archived_snapshot = None
    if (
        protocol.status == ProtokollStatus.SIGNED
        and isinstance(protocol.export_snapshot, dict)
        and isinstance(protocol.export_snapshot.get("rooms"), list)
    ):
        archived_snapshot = protocol.export_snapshot
    archived_apartment_label = _archived_assignment_label(protocol, "Wohnung")
    archived_tenant_name = _archived_tenant_name(protocol)
    return render(
        request,
        "wohnungsverwaltung/handover_protocol_detail.html",
        {
            "protocol": protocol,
            "representative_name": _representative_name(protocol, request.user),
            "protocol_type_label": HANDOVER_TYPE_LABELS[protocol.protokoll_typ],
            "handover_status_label": HANDOVER_STATUS_LABELS[protocol.uebergabe_status],
            "acceptance_status_label": ACCEPTANCE_STATUS_LABELS[protocol.abnahme_status],
            "protocol_status_label": PROTOCOL_STATUS_LABELS[protocol.status],
            "archived_snapshot": archived_snapshot,
            "apartment_label": archived_apartment_label or str(protocol.wohnung),
            "uses_current_apartment_label": protocol.status == ProtokollStatus.SIGNED
            and not archived_apartment_label,
            "tenant_name": archived_tenant_name or str(protocol.person),
            "uses_current_tenant_name": protocol.status == ProtokollStatus.SIGNED
            and not archived_tenant_name,
            "can_manage_handover_photos": can_manage_handover_photos,
            "move_in_reference": move_in_reference,
            **_move_in_reference_context(move_in_reference),
            "draft_key_to_clear": request.session.pop("handover_protocol_draft_key_to_clear", ""),
        },
    )


@employee_required
@protocol_mutation
def handover_protocol_edit(request: HttpRequest, protocol_id) -> HttpResponse:
    protocol = get_object_or_404(Protokoll, pk=protocol_id)
    if protocol.status != ProtokollStatus.OPEN:
        messages.warning(request, "Bestätigte Protokolle können nicht mehr bearbeitet werden.")
        return redirect("wohnungsverwaltung:handover_protocol_detail", protocol_id=protocol.pk)

    draft_scope = f"edit:{protocol.pk}"
    server_draft = _draft_for_form(request, draft_scope)
    selected_wohnung_id = request.POST.get("wohnung") or request.GET.get("wohnung")
    selected_person_id = (
        request.POST.get("person") or request.GET.get("person") or protocol.person_id
    )
    form = HandoverProtocolForm(
        request.POST or None,
        instance=protocol,
        wohnung_id=selected_wohnung_id or protocol.wohnung_id,
        employee=request.user,
        initial={"uebergabe_zeitpunkt": request.GET["uebergabe_zeitpunkt"]}
        if "uebergabe_zeitpunkt" in request.GET
        else None,
    )
    _set_selected_person_initial(form, selected_person_id)
    form_valid = request.method == "POST" and form.is_valid()
    can_manage_handover_photos = _can_manage_handover_photos(request)
    room_formset = InlineRoomChecklistFormSet(
        data=request.POST or None,
        files=request.FILES or None,
        prefix="rooms",
        initial=_protocol_room_initial(protocol) if request.method != "POST" else None,
        form_kwargs={
            "wohnung_id": _valid_wohnung_id(selected_wohnung_id or protocol.wohnung_id),
            "allow_photo_upload": can_manage_handover_photos,
            "protocol": protocol,
            "removed_rooms": getattr(form, "cleaned_data", {}).get("removed_rooms", ()),
        },
    )
    key_formset = HandoverKeyFormSet(
        request.POST or None,
        prefix="keys",
        initial=_protocol_key_initial(protocol) if request.method != "POST" else None,
        form_kwargs={"protocol": protocol},
    )
    move_in_reference = None
    if can_manage_handover_photos:
        move_in_reference = _move_in_reference_for_apartment(
            _valid_wohnung_id(selected_wohnung_id or protocol.wohnung_id),
            before=_handover_time_for_form(form),
            person_id=_valid_person_id(selected_person_id),
        )
    if (
        request.method == "POST"
        and form_valid
        and room_formset.is_valid()
        and key_formset.is_valid()
    ):
        try:
            with handover_photo_upload() as stored_photo_files:
                _lock_handover_person(form)
                protocol = form.save()
                _save_inline_protocol_entries(
                    protocol,
                    room_formset,
                    key_formset,
                    stored_photo_files,
                    removed_rooms=form.cleaned_data["removed_rooms"],
                )
                _delete_draft(request, draft_scope)
        except ValidationError as error:
            protocol.refresh_from_db()
            form.add_error(None, error)
        except (HandoverPhotoStorageError, DatabaseError) as error:
            logger.error("Protocol edit failed (%s).", type(error).__name__)
            protocol.refresh_from_db()
            form.add_error(None, PHOTO_SAVE_ERROR)
        else:
            request.session["handover_protocol_draft_key_to_clear"] = _draft_storage_key(
                request, draft_scope
            )
            messages.success(request, "Das Übergabeprotokoll wurde aktualisiert.")
            return redirect("wohnungsverwaltung:handover_protocol_detail", protocol_id=protocol.pk)

    return render(
        request,
        "wohnungsverwaltung/handover_protocol_form.html",
        {
            "form": form,
            "page_title": "Übergabeprotokoll bearbeiten",
            "submit_label": "Änderungen speichern",
            "protocol": protocol,
            "room_formset": room_formset,
            "room_form_groups": _room_form_groups(
                room_formset, request.POST.getlist("removed_rooms")
            ),
            "key_formset": key_formset,
            "move_in_reference": move_in_reference,
            "meter_comparison_rows": _meter_comparison_rows(form, move_in_reference),
            "can_manage_handover_photos": can_manage_handover_photos,
            **_move_in_reference_context(move_in_reference),
            "draft_scope": draft_scope,
            "draft_storage_key": _draft_storage_key(request, draft_scope),
            **_draft_form_context(server_draft),
        },
    )


@employee_required
@protocol_mutation
def handover_protocol_room_create(request: HttpRequest, protocol_id) -> HttpResponse:
    protocol = get_object_or_404(Protokoll, pk=protocol_id)
    if protocol.status != ProtokollStatus.OPEN:
        messages.warning(request, "Bestätigte Protokolle können nicht mehr bearbeitet werden.")
        return redirect("wohnungsverwaltung:handover_protocol_detail", protocol_id=protocol.pk)

    form = RoomProtocolForm(request.POST or None, protocol=protocol)
    if request.method == "POST" and form.is_valid():
        master_room = form.cleaned_data["raum"]
        room = Raumprotokoll.objects.create(
            protokoll=protocol,
            raum=master_room,
            name=master_room.name,
        )
        messages.success(request, "Der Raum wurde für das Übergabeprotokoll angelegt.")
        return redirect(
            "wohnungsverwaltung:handover_protocol_room_detail",
            protocol_id=protocol.pk,
            room_id=room.pk,
        )

    return render(
        request,
        "wohnungsverwaltung/handover_protocol_room_form.html",
        {"form": form, "protocol": protocol},
    )


@employee_required
@protocol_mutation
def handover_protocol_room_detail(request: HttpRequest, protocol_id, room_id) -> HttpResponse:
    protocol = get_object_or_404(Protokoll, pk=protocol_id)
    room = get_object_or_404(
        Raumprotokoll.objects.prefetch_related("raum_merkmale__merkmal", "raum_merkmale__fotos"),
        pk=room_id,
        protokoll=protocol,
    )
    if protocol.status != ProtokollStatus.OPEN:
        messages.warning(request, "Bestätigte Protokolle können nicht mehr bearbeitet werden.")
        return redirect("wohnungsverwaltung:handover_protocol_detail", protocol_id=protocol.pk)

    can_manage_handover_photos = _can_manage_handover_photos(request)
    move_in_reference = None
    if can_manage_handover_photos:
        move_in_reference = _attach_move_in_photo_references(protocol, [room])

    form = RoomChecklistItemForm(request.POST or None, initial={"bereich": room.name}, room=room)
    if request.method == "POST" and form.is_valid():
        form.save(room)
        messages.success(request, "Der Prüfpunkt wurde erfasst.")
        return redirect(
            "wohnungsverwaltung:handover_protocol_room_detail",
            protocol_id=protocol.pk,
            room_id=room.pk,
        )

    return render(
        request,
        "wohnungsverwaltung/handover_protocol_room_detail.html",
        {
            "form": form,
            "protocol": protocol,
            "room": room,
            "move_in_reference": move_in_reference,
            "can_manage_handover_photos": can_manage_handover_photos,
        },
    )


@employee_required
@protocol_mutation
def handover_protocol_room_delete(request: HttpRequest, protocol_id, room_id) -> HttpResponse:
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    protocol = get_object_or_404(Protokoll, pk=protocol_id)
    room = get_object_or_404(Raumprotokoll, pk=room_id, protokoll=protocol)
    if protocol.status != ProtokollStatus.OPEN:
        messages.warning(request, "Bestätigte Protokolle können nicht mehr bearbeitet werden.")
        return redirect("wohnungsverwaltung:handover_protocol_detail", protocol_id=protocol.pk)

    with transaction.atomic():
        _delete_checklist_photos(RaumMerkmalFoto.objects.filter(raum_merkmal__raumprotokoll=room))
        room.delete()
    messages.success(request, "Der Raum wurde aus dem Übergabeprotokoll entfernt.")
    return redirect("wohnungsverwaltung:handover_protocol_detail", protocol_id=protocol.pk)


@employee_required
@protocol_mutation
def handover_protocol_checklist_item_delete(
    request: HttpRequest, protocol_id, room_id, item_id
) -> HttpResponse:
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    protocol = get_object_or_404(Protokoll, pk=protocol_id)
    room = get_object_or_404(Raumprotokoll, pk=room_id, protokoll=protocol)
    checklist_item = get_object_or_404(RaumMerkmal, pk=item_id, raumprotokoll=room)
    if protocol.status != ProtokollStatus.OPEN:
        messages.warning(request, "Bestätigte Protokolle können nicht mehr bearbeitet werden.")
        return redirect("wohnungsverwaltung:handover_protocol_detail", protocol_id=protocol.pk)

    with transaction.atomic():
        _delete_checklist_photos(checklist_item.fotos.all())
        checklist_item.delete()
    messages.success(request, "Der Prüfpunkt wurde aus dem Raum entfernt.")
    return redirect(
        "wohnungsverwaltung:handover_protocol_room_detail",
        protocol_id=protocol.pk,
        room_id=room.pk,
    )


@employee_required
@protocol_mutation
def handover_protocol_checklist_item_photo_upload(
    request: HttpRequest, protocol_id, room_id, item_id
) -> HttpResponse:
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    protocol = get_object_or_404(Protokoll, pk=protocol_id)
    room = get_object_or_404(Raumprotokoll, pk=room_id, protokoll=protocol)
    checklist_item = get_object_or_404(RaumMerkmal, pk=item_id, raumprotokoll=room)
    if protocol.status != ProtokollStatus.OPEN:
        messages.warning(request, "Bestätigte Protokolle können nicht mehr bearbeitet werden.")
        return redirect("wohnungsverwaltung:handover_protocol_detail", protocol_id=protocol.pk)

    form = RoomChecklistPhotoUploadForm(
        request.POST,
        request.FILES,
        existing_photos=checklist_item.fotos.all(),
    )
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        return redirect(_photo_return_url(request, protocol, room, checklist_item))

    photos_to_save = [
        (photo, calculate_photo_checksum(photo)) for photo in form.cleaned_data["fotos"]
    ]

    if not photos_to_save:
        messages.info(request, "Dieses Foto ist für den Prüfpunkt bereits gespeichert.")
        return redirect(_photo_return_url(request, protocol, room, checklist_item))

    try:
        with handover_photo_upload() as stored_photo_files:
            for photo, checksum in photos_to_save:
                save_handover_photo(
                    RaumMerkmalFoto(
                        raum_merkmal=checklist_item,
                        datei=photo,
                        content_type=verified_photo_content_type(photo),
                        dateigroesse=photo.size,
                        inhalt_hash_sha256=checksum,
                    ),
                    stored_photo_files,
                )
    except IntegrityError:
        messages.info(request, "Dieses Foto ist für den Prüfpunkt bereits gespeichert.")
    except (HandoverPhotoStorageError, DatabaseError) as error:
        logger.error("Protocol photo upload failed (%s).", type(error).__name__)
        messages.error(request, PHOTO_SAVE_ERROR)
    else:
        messages.success(request, "Die Fotos wurden am Prüfpunkt gespeichert.")
    return redirect(_photo_return_url(request, protocol, room, checklist_item))


@employee_required
@never_cache
def handover_protocol_checklist_item_photo_view(
    request: HttpRequest, protocol_id, room_id, item_id, photo_id
) -> HttpResponse:
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    photo = get_object_or_404(
        RaumMerkmalFoto.objects.select_related("raum_merkmal__raumprotokoll__protokoll"),
        pk=photo_id,
        raum_merkmal_id=item_id,
        raum_merkmal__raumprotokoll_id=room_id,
        raum_merkmal__raumprotokoll__protokoll_id=protocol_id,
    )
    content_type = _stored_photo_content_type(photo)
    response = FileResponse(photo.datei.open("rb"), content_type=content_type)
    response["X-Content-Type-Options"] = "nosniff"
    return response


@employee_required
@protocol_mutation
def handover_protocol_checklist_item_photo_delete(
    request: HttpRequest, protocol_id, room_id, item_id, photo_id
) -> HttpResponse:
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    protocol = get_object_or_404(Protokoll, pk=protocol_id)
    room = get_object_or_404(Raumprotokoll, pk=room_id, protokoll=protocol)
    checklist_item = get_object_or_404(RaumMerkmal, pk=item_id, raumprotokoll=room)
    photo = get_object_or_404(RaumMerkmalFoto, pk=photo_id, raum_merkmal=checklist_item)
    if protocol.status != ProtokollStatus.OPEN:
        messages.warning(request, "Bestätigte Protokolle können nicht mehr bearbeitet werden.")
        return redirect("wohnungsverwaltung:handover_protocol_detail", protocol_id=protocol.pk)

    _delete_checklist_photos([photo])
    messages.success(request, "Das Foto wurde vom Prüfpunkt entfernt.")
    return redirect(_photo_return_url(request, protocol, room, checklist_item))


def _delete_checklist_photos(photos) -> None:
    for photo in list(photos):
        delete_handover_photo(photo)


def _photo_return_url(
    request: HttpRequest,
    protocol: Protokoll,
    room: Raumprotokoll,
    checklist_item: RaumMerkmal,
) -> str:
    if request.POST.get("return_to") == "overview":
        detail_url = reverse("wohnungsverwaltung:handover_protocol_detail", args=[protocol.pk])
        return f"{detail_url}#pruefpunkt-{checklist_item.pk}"
    return reverse(
        "wohnungsverwaltung:handover_protocol_room_detail",
        kwargs={"protocol_id": protocol.pk, "room_id": room.pk},
    )


def _handover_time_for_form(form: HandoverProtocolForm):
    try:
        return form.fields["uebergabe_zeitpunkt"].clean(form["uebergabe_zeitpunkt"].value())
    except ValidationError:
        return None


def _move_in_reference_for_apartment(
    wohnung_id,
    before=None,
    person_id=None,
) -> Protokoll | None:
    if wohnung_id is None:
        return None
    references = Protokoll.objects.filter(
        wohnung_id=wohnung_id,
        protokoll_typ=ProtokollTyp.MOVE_IN,
        status=ProtokollStatus.SIGNED,
    )
    if person_id is not None:
        references = references.filter(person_id=person_id)
    if before is not None:
        historical_reference = _latest_move_in_reference(
            references.filter(uebergabe_zeitpunkt__lte=before)
        )
        if historical_reference is not None or person_id is None:
            return historical_reference
    return _latest_move_in_reference(references)


def _latest_move_in_reference(references) -> Protokoll | None:
    return (
        references.select_related("person")
        .prefetch_related(
            "raeume__raum_merkmale__merkmal",
            "raeume__raum_merkmale__fotos",
        )
        .order_by("-uebergabe_zeitpunkt", "-created_at")
        .first()
    )


def _move_in_reference_context(move_in_reference: Protokoll | None) -> dict[str, str]:
    if move_in_reference is None:
        return {
            "reference_handover_status_label": "",
            "reference_acceptance_status_label": "",
        }
    return {
        "reference_handover_status_label": HANDOVER_STATUS_LABELS[
            move_in_reference.uebergabe_status
        ],
        "reference_acceptance_status_label": ACCEPTANCE_STATUS_LABELS[
            move_in_reference.abnahme_status
        ],
    }


def _meter_comparison_rows(
    form: HandoverProtocolForm, move_in_reference: Protokoll | None
) -> list[dict[str, object]]:
    return [
        {
            "label": label,
            "number": (
                getattr(form.selected_wohnung, number_field)
                if form.selected_wohnung is not None
                else ""
            ),
            "old_reading": (
                getattr(move_in_reference, reading_field) if move_in_reference is not None else None
            ),
            "field": form[reading_field],
        }
        for reading_field, number_field, label in METER_READING_FIELDS
    ]


def _set_selected_person_initial(form: HandoverProtocolForm, person_id: str | UUID | None) -> None:
    """Keep the selected tenant visible after dynamic form fields reload."""
    if form.is_bound:
        return
    selected_person_id = _valid_person_id(person_id)
    if selected_person_id is None:
        return
    if form.fields["person"].queryset.filter(pk=selected_person_id).exists():
        form.initial["person"] = selected_person_id


def _attach_move_in_photo_references(protocol: Protokoll, rooms) -> Protokoll | None:
    """Attach photos from the latest signed move-in to matching move-out items."""
    if protocol.protokoll_typ != ProtokollTyp.MOVE_OUT:
        return None

    move_in_protocol = _move_in_reference_for_apartment(
        protocol.wohnung_id,
        before=protocol.uebergabe_zeitpunkt,
        person_id=protocol.person_id,
    )
    if move_in_protocol is None:
        return None

    move_in_rooms_by_id = {
        move_in_room.raum_id: move_in_room for move_in_room in move_in_protocol.raeume.all()
    }
    move_in_items_by_checkpoint = {}
    for move_in_room in move_in_protocol.raeume.all():
        for move_in_item in move_in_room.raum_merkmale.all():
            checkpoint_key = (move_in_room.raum_id, move_in_item.merkmal_id)
            move_in_items_by_checkpoint[checkpoint_key] = move_in_item

    for room in rooms:
        move_in_room = move_in_rooms_by_id.get(room.raum_id)
        current_feature_ids = {
            checklist_item.merkmal_id for checklist_item in room.raum_merkmale.all()
        }
        room.einzugspruefpunkte_ohne_match = (
            [
                move_in_item
                for move_in_item in move_in_room.raum_merkmale.all()
                if move_in_item.merkmal_id not in current_feature_ids
            ]
            if move_in_room
            else []
        )
        for checklist_item in room.raum_merkmale.all():
            checkpoint_key = (room.raum_id, checklist_item.merkmal_id)
            move_in_item = move_in_items_by_checkpoint.get(checkpoint_key)
            checklist_item.einzugspruefpunkt = move_in_item
            checklist_item.einzugsfotos = list(move_in_item.fotos.all()) if move_in_item else []
            checklist_item.einzugsprotokoll = move_in_protocol if move_in_item else None
    return move_in_protocol


@employee_required
@protocol_mutation
def handover_protocol_key_create(request: HttpRequest, protocol_id) -> HttpResponse:
    protocol = get_object_or_404(Protokoll, pk=protocol_id)
    if protocol.status != ProtokollStatus.OPEN:
        messages.warning(request, "Bestätigte Protokolle können nicht mehr bearbeitet werden.")
        return redirect("wohnungsverwaltung:handover_protocol_detail", protocol_id=protocol.pk)

    form = HandoverKeyForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        key = form.save(commit=False)
        key.protokoll = protocol
        key.save()
        messages.success(request, "Der Schlüssel wurde im Übergabeprotokoll erfasst.")
        return redirect("wohnungsverwaltung:handover_protocol_detail", protocol_id=protocol.pk)

    return render(
        request,
        "wohnungsverwaltung/handover_protocol_key_form.html",
        {"form": form, "protocol": protocol},
    )


@employee_required
@protocol_mutation
def handover_protocol_key_delete(request: HttpRequest, protocol_id, key_id) -> HttpResponse:
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    protocol = get_object_or_404(Protokoll, pk=protocol_id)
    key = get_object_or_404(ProtokollSchluessel, pk=key_id, protokoll=protocol)
    if protocol.status != ProtokollStatus.OPEN:
        messages.warning(request, "Bestätigte Protokolle können nicht mehr bearbeitet werden.")
        return redirect("wohnungsverwaltung:handover_protocol_detail", protocol_id=protocol.pk)

    key.delete()
    messages.success(request, "Die Schlüsselposition wurde aus dem Übergabeprotokoll entfernt.")
    return redirect("wohnungsverwaltung:handover_protocol_detail", protocol_id=protocol.pk)


def _representative_name(protocol, user):
    from .handover_export import employee_name

    if protocol.status == ProtokollStatus.OPEN:
        return employee_name(user) or protocol.vermieter_name
    signature = protocol.unterschriften.filter(rolle="mitarbeiter").first()
    return signature.name if signature else protocol.vermieter_name


def _protocol_completion_errors(protocol: Protokoll) -> list[str]:
    errors = []
    required_text_fields = {
        "vermieter_name": "die Vertretung des Vermieters",
        "zaehlernummer_wasser_kalt": "die Zählernummer für Kaltwasser",
        "zaehlernummer_wasser_warm": "die Zählernummer für Warmwasser",
        "zaehlernummer_heizung": "die Zählernummer für Heizung",
        "heizungsablesungen": "die Zusatzablesungen der Heizung",
        "zaehlernummer_strom": "die Zählernummer für Strom",
    }
    for field_name, label in required_text_fields.items():
        if not getattr(protocol, field_name).strip():
            errors.append(f"Für die Bestätigung fehlt {label}.")

    if (
        protocol.protokoll_typ == ProtokollTyp.MOVE_OUT
        and not protocol.mieter_zukuenftige_anschrift.strip()
    ):
        errors.append("Für den Auszug fehlt die zukünftige Anschrift.")

    if not list(protocol.protokoll_schluessel.all()):
        errors.append("Für die Bestätigung muss mindestens eine Schlüsselposition erfasst sein.")

    rooms = list(protocol.raeume.all())
    if not rooms:
        errors.append("Für die Bestätigung muss mindestens ein Raum mit Prüfpunkten erfasst sein.")

    for room in rooms:
        checklist_items = list(room.raum_merkmale.all())
        if not checklist_items:
            errors.append(f"Für den Raum „{room.name}“ fehlt mindestens ein Prüfpunkt.")
            continue
        for checklist_item in checklist_items:
            value = checklist_item.wert if isinstance(checklist_item.wert, dict) else {}
            if not str(value.get("text", "")).strip():
                errors.append(f"Für den Prüfpunkt in „{room.name}“ fehlt eine Feststellung.")
    return errors


def _key_form_initial(wohnung) -> list[dict[str, object]]:
    if wohnung is None:
        return []
    return [
        {
            "anzahl": key.anzahl,
            "raum_bezeichnung": key.bezeichnung,
            "aufschrift": key.aufschrift,
        }
        for key in wohnung.schluessel.order_by("bezeichnung")
    ]


def _save_inline_protocol_entries(
    protocol, room_formset, key_formset, stored_photo_files, *, removed_rooms=()
) -> None:
    removed_rooms = list(removed_rooms)
    removed_ids = {room.pk for room in removed_rooms}
    for room in removed_rooms:
        _delete_checklist_photos(RaumMerkmalFoto.objects.filter(raum_merkmal__raumprotokoll=room))
        room.delete()
    for room_form in room_formset.deleted_forms:
        item = room_form.cleaned_data.get("pruefpunkt")
        if item is not None and item.raumprotokoll_id not in removed_ids:
            _delete_checklist_photos(item.fotos.all())
            item.delete()
    for room_form in room_formset:
        source_room = room_form.cleaned_data.get("raumprotokoll")
        item = room_form.cleaned_data.get("pruefpunkt")
        if (source_room is not None and source_room.pk in removed_ids) or (
            item is not None and item.raumprotokoll_id in removed_ids
        ):
            continue
        if (
            room_form.cleaned_data
            and not room_form.cleaned_data.get("DELETE")
            and room_form.has_entry()
        ):
            room_form.save(protocol, stored_photo_files)

    for key_form in key_formset:
        if key_form.cleaned_data.get("DELETE"):
            key = key_form.cleaned_data.get("schluessel")
            if key is not None:
                key.delete()
            continue
        if not key_form.cleaned_data:
            continue
        key = key_form.save(commit=False)
        key.protokoll = protocol
        key.save()


def _protocol_room_initial(protocol):
    values = []
    for room in protocol.raeume.prefetch_related("raum_merkmale__merkmal").order_by("name", "pk"):
        items = list(room.raum_merkmale.all())
        if not items:
            values.append({"raum": room.raum_id, "raumprotokoll": room.pk})
        for item in items:
            value = item.wert if isinstance(item.wert, dict) else {}
            values.append(
                {
                    "raumprotokoll": room.pk,
                    "pruefpunkt": item.pk,
                    "raum": room.raum_id,
                    "bereich": item.merkmal.bereich,
                    "merkmal": item.merkmal_id,
                    "wert": value.get("text", ""),
                    "zusatzangaben": json.dumps(value.get("angaben", {}), ensure_ascii=False),
                }
            )
    return values


def _protocol_key_initial(protocol):
    fields = HandoverKeyForm._meta.fields
    return [
        {"schluessel": key.pk, **{field: getattr(key, field) for field in fields}}
        for key in protocol.protokoll_schluessel.order_by("raum_bezeichnung", "pk")
    ]


def _room_form_groups(room_formset, removed_rooms=()) -> list[dict[str, object]]:
    groups: list[dict[str, object]] = []
    removed_ids = set(removed_rooms)
    for room_form in room_formset:
        cleaned_data = getattr(room_form, "cleaned_data", {})
        room_name = cleaned_data.get("raum") or room_form["raum"].value() or ""
        room_protocol_id = str(room_form["raumprotokoll"].value() or "")
        if (
            not groups
            or groups[-1]["name"] != room_name
            or groups[-1]["room_protocol_id"] != room_protocol_id
        ):
            groups.append(
                {
                    "name": room_name,
                    "room_form": room_form,
                    "checklist_forms": [room_form],
                    "room_protocol_id": room_protocol_id,
                    "remove_room": room_protocol_id in removed_ids,
                }
            )
            continue
        groups[-1]["checklist_forms"].append(room_form)
    return groups


@employee_required
def wohnung_list(request: HttpRequest) -> HttpResponse:
    wohnungen = Wohnung.objects.order_by("etage", "wohnungsnummer", "pk")
    filters = ApartmentManagementFilterForm(
        request.GET,
        floors=Wohnung.objects.order_by("etage").values_list("etage", flat=True).distinct(),
    )
    filters.is_valid()
    if filters.cleaned_data.get("status"):
        wohnungen = wohnungen.filter(status=filters.cleaned_data["status"])
    if filters.cleaned_data.get("floor"):
        wohnungen = wohnungen.filter(etage__in=filters.cleaned_data["floor"])
    context = _table_filter_context(
        filters,
        (
            ("floor", "Etage", ("floor",)),
            ("status", "Status", ("status",)),
        ),
    )
    context.update(wohnungen=wohnungen, filters=filters, inventory_exists=Wohnung.objects.exists())
    return render(request, "wohnungsverwaltung/wohnung_list.html", context)


@employee_required
def wohnung_create(request: HttpRequest) -> HttpResponse:
    return _wohnung_form(request, Wohnung(), "Wohnung anlegen")


@employee_required
def wohnung_edit(request: HttpRequest, wohnung_id) -> HttpResponse:
    wohnung = get_object_or_404(
        Wohnung.objects.annotate(
            rental_confirmation=Subquery(
                Rental.objects.filter(wohnung_id=OuterRef("pk")).values("pk")[:1]
            )
        ),
        pk=wohnung_id,
    )
    return _wohnung_form(request, wohnung, "Wohnung bearbeiten")


def _wohnung_form(request: HttpRequest, wohnung: Wohnung, title: str) -> HttpResponse:
    rental_confirmation = (
        request.POST.get("rental_confirmation", "")
        if request.method == "POST"
        else str(getattr(wohnung, "rental_confirmation", "") or "")
    )
    if request.method == "POST":
        form = WohnungForm(request.POST, instance=wohnung)
        schluessel_formset = SchluesselFormSet(
            request.POST,
            instance=wohnung,
            prefix="schluessel",
        )
        if form.is_valid() and schluessel_formset.is_valid():
            with transaction.atomic():
                if not wohnung._state.adding:
                    current_requirements_version = (
                        Wohnung.objects.select_for_update()
                        .filter(pk=wohnung.pk)
                        .values_list("requirements_version", flat=True)
                        .first()
                    )
                    if request.POST.get("requirements_version") != str(
                        current_requirements_version
                    ):
                        messages.warning(
                            request,
                            "Die Wohnungsanforderungen wurden zwischenzeitlich geändert. "
                            "Bitte prüfen Sie den aktuellen Stand und speichern Sie Ihre "
                            "Änderungen erneut.",
                        )
                        return redirect("verwaltung:wohnung_edit", wohnung_id=wohnung.pk)
                    current_rental = str(
                        Rental.objects.filter(wohnung_id=wohnung.pk)
                        .values_list("pk", flat=True)
                        .first()
                        or ""
                    )
                    if rental_confirmation != current_rental:
                        messages.warning(
                            request,
                            "Die Vermietung wurde zwischenzeitlich abgeschlossen. "
                            "Bitte prüfen Sie den aktuellen Wohnungsstatus und speichern "
                            "Sie Ihre Änderungen erneut.",
                        )
                        return redirect("verwaltung:wohnung_edit", wohnung_id=wohnung.pk)
                wohnung = form.save(commit=False)
                wohnung.save(notification_origin=request.build_absolute_uri("/"))
                form.save_m2m()
                schluessel_formset.instance = wohnung
                schluessel_formset.save()
            messages.success(request, "Die Wohnungsstammdaten wurden gespeichert.")
            return redirect("verwaltung:wohnung_edit", wohnung_id=wohnung.pk)
    else:
        form = WohnungForm(instance=wohnung)
        schluessel_formset = SchluesselFormSet(instance=wohnung, prefix="schluessel")

    return render(
        request,
        "wohnungsverwaltung/wohnung_form.html",
        {
            "form": form,
            "raeume": wohnung.raeume.order_by("name") if not wohnung._state.adding else (),
            "apartment_is_saved": not wohnung._state.adding,
            "schluessel_formset": schluessel_formset,
            "title": title,
            "wohnung": wohnung,
            "rental_confirmation": rental_confirmation,
            "requirements_version": (
                request.POST.get("requirements_version", "")
                if request.method == "POST"
                else wohnung.requirements_version
            ),
        },
    )


@employee_required
def raum_create(request: HttpRequest, wohnung_id) -> HttpResponse:
    wohnung = get_object_or_404(Wohnung, pk=wohnung_id)
    return _raum_form(request, wohnung, Raum(wohnung=wohnung), "Raum anlegen")


@employee_required
def raum_edit(request: HttpRequest, wohnung_id, raum_id) -> HttpResponse:
    wohnung = get_object_or_404(Wohnung, pk=wohnung_id)
    raum = get_object_or_404(Raum, pk=raum_id, wohnung=wohnung)
    return _raum_form(request, wohnung, raum, "Raum bearbeiten")


def _raum_form(request: HttpRequest, wohnung: Wohnung, raum: Raum, title: str) -> HttpResponse:
    form = RaumForm(request.POST or None, instance=raum)
    if request.method == "POST" and form.is_valid():
        saved_room = form.save(commit=False)
        saved_room.wohnung = wohnung
        try:
            with transaction.atomic():
                saved_room.save()
        except IntegrityError:
            form.add_error("name", "Diese Raumbezeichnung gibt es in der Wohnung bereits.")
        else:
            messages.success(request, "Der Raum wurde gespeichert.")
            return redirect("verwaltung:wohnung_edit", wohnung_id=wohnung.pk)
    return render(
        request,
        "wohnungsverwaltung/raum_form.html",
        {"form": form, "wohnung": wohnung, "title": title},
    )


@employee_required
def raum_delete(request: HttpRequest, wohnung_id, raum_id) -> HttpResponse:
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    wohnung = get_object_or_404(Wohnung, pk=wohnung_id)
    raum = get_object_or_404(Raum, pk=raum_id, wohnung=wohnung)
    try:
        raum.delete()
    except ProtectedError:
        messages.error(request, "Der Raum wird bereits in einem Übergabeprotokoll verwendet.")
    else:
        messages.success(request, "Der Raum wurde gelöscht.")
    return redirect("verwaltung:wohnung_edit", wohnung_id=wohnung.pk)


@employee_required
def merkmal_list(request: HttpRequest) -> HttpResponse:
    merkmale = Merkmal.objects.order_by("bereich", "bezeichnung")
    filters = MerkmalManagementFilterForm(
        request.GET,
        bereiche=Merkmal.objects.order_by("bereich").values_list("bereich", flat=True).distinct(),
        bezeichnungen=Merkmal.objects.order_by("bezeichnung")
        .values_list("bezeichnung", flat=True)
        .distinct(),
        datentypen=Merkmal.objects.order_by("datentyp")
        .values_list("datentyp", flat=True)
        .distinct(),
    )
    filters.is_valid()
    if filters.cleaned_data.get("bereich"):
        merkmale = merkmale.filter(bereich__in=filters.cleaned_data["bereich"])
    if filters.cleaned_data.get("bezeichnung"):
        merkmale = merkmale.filter(bezeichnung__in=filters.cleaned_data["bezeichnung"])
    if filters.cleaned_data.get("datentyp"):
        merkmale = merkmale.filter(datentyp__in=filters.cleaned_data["datentyp"])
    context = _table_filter_context(
        filters,
        (
            ("area", "Wo wird geprüft?", ("bereich",)),
            ("feature", "Was wird geprüft?", ("bezeichnung",)),
            ("rating", "Vorgegebene Bewertung", ("datentyp",)),
        ),
    )
    context.update(merkmale=merkmale, filters=filters, inventory_exists=Merkmal.objects.exists())
    return render(request, "wohnungsverwaltung/merkmal_list.html", context)


@employee_required
def merkmal_create(request: HttpRequest) -> HttpResponse:
    return _merkmal_form(request, Merkmal(), "Prüfvorlage anlegen")


@employee_required
def merkmal_edit(request: HttpRequest, merkmal_id) -> HttpResponse:
    merkmal = get_object_or_404(Merkmal, pk=merkmal_id)
    return _merkmal_form(request, merkmal, "Prüfvorlage bearbeiten")


def _merkmal_form(request: HttpRequest, merkmal: Merkmal, title: str) -> HttpResponse:
    if request.method == "POST":
        form = MerkmalForm(request.POST, instance=merkmal)
        option_formset = MerkmalOptionFormSet(request.POST, prefix="optionen")
        if form.is_valid() and option_formset.is_valid():
            saved_feature = form.save(commit=False)
            saved_feature.optionen = [
                option_form.cleaned_data["wert"].strip()
                for option_form in option_formset
                if option_form.cleaned_data
                and not option_form.cleaned_data.get("DELETE")
                and option_form.cleaned_data["wert"].strip()
            ]
            saved_feature.save()
            messages.success(request, "Die Prüfvorlage wurde gespeichert.")
            return redirect("verwaltung:merkmal_edit", merkmal_id=saved_feature.pk)
    else:
        form = MerkmalForm(instance=merkmal)
        existing_options = merkmal.optionen if isinstance(merkmal.optionen, list) else []
        option_formset = MerkmalOptionFormSet(
            initial=[{"wert": option} for option in existing_options],
            prefix="optionen",
        )
    return render(
        request,
        "wohnungsverwaltung/merkmal_form.html",
        {"form": form, "option_formset": option_formset, "title": title},
    )


@employee_required
def stellplatz_list(request: HttpRequest) -> HttpResponse:
    stellplaetze = Stellplatz.objects.order_by("name", "pk").prefetch_related(
        "zuordnungen__wohnung"
    )
    filters = ParkingManagementFilterForm(request.GET)
    filters.is_valid()
    if filters.cleaned_data.get("type"):
        stellplaetze = stellplaetze.filter(stellplatz_typ=filters.cleaned_data["type"])
    if filters.cleaned_data.get("assignment"):
        stellplaetze = stellplaetze.filter(
            zuordnungen__isnull=filters.cleaned_data["assignment"] == "unassigned"
        )
    context = _table_filter_context(
        filters,
        (
            ("type", "Typ", ("type",)),
            ("assignment", "Zuordnung", ("assignment",)),
        ),
    )
    context.update(
        stellplaetze=stellplaetze, filters=filters, inventory_exists=Stellplatz.objects.exists()
    )
    return render(request, "wohnungsverwaltung/stellplatz_list.html", context)


@employee_required
def stellplatz_create(request: HttpRequest) -> HttpResponse:
    return _stellplatz_form(request, Stellplatz(), "Stellplatz anlegen")


@employee_required
def stellplatz_edit(request: HttpRequest, stellplatz_id) -> HttpResponse:
    stellplatz = get_object_or_404(Stellplatz, pk=stellplatz_id)
    return _stellplatz_form(request, stellplatz, "Stellplatz bearbeiten")


def _stellplatz_form(request: HttpRequest, stellplatz: Stellplatz, title: str) -> HttpResponse:
    zuordnung = (
        StellplatzZuordnung.objects.filter(stellplatz=stellplatz).first()
        if not stellplatz._state.adding
        else None
    ) or StellplatzZuordnung(stellplatz=stellplatz)
    if request.method == "POST":
        form = StellplatzForm(request.POST, instance=stellplatz)
        zuordnung_form = StellplatzZuordnungForm(request.POST, instance=zuordnung)
        if form.is_valid() and zuordnung_form.is_valid():
            try:
                with transaction.atomic():
                    if not stellplatz._state.adding:
                        get_object_or_404(Stellplatz.objects.select_for_update(), pk=stellplatz.pk)
                        # The relation may have changed while these forms were validated.
                        zuordnung = StellplatzZuordnung.objects.filter(
                            stellplatz=stellplatz
                        ).first()
                        if zuordnung is None:
                            zuordnung = StellplatzZuordnung(stellplatz=stellplatz)
                    stellplatz = form.save()
                    selected_unit = zuordnung_form.cleaned_data["wohnung"]
                    if selected_unit is None:
                        if not zuordnung._state.adding:
                            zuordnung.delete()
                    else:
                        zuordnung.stellplatz = stellplatz
                        zuordnung.wohnung = selected_unit
                        zuordnung.save()
            except IntegrityError:
                zuordnung_form.add_error(
                    "wohnung",
                    "Die Stellplatzzuordnung konnte nicht gespeichert werden. "
                    "Bitte prüfen Sie die aktuelle Zuordnung und versuchen Sie es erneut.",
                )
            else:
                messages.success(request, "Der Stellplatz und seine Zuordnung wurden gespeichert.")
                return redirect("verwaltung:stellplatz_edit", stellplatz_id=stellplatz.pk)
    else:
        form = StellplatzForm(instance=stellplatz)
        zuordnung_form = StellplatzZuordnungForm(instance=zuordnung)

    return render(
        request,
        "wohnungsverwaltung/stellplatz_form.html",
        {
            "form": form,
            "stellplatz": stellplatz,
            "title": title,
            "zuordnung_form": zuordnung_form,
        },
    )


@user_management_required
def user_account_list(request: HttpRequest) -> HttpResponse:
    user_model = get_user_model()
    accounts = (
        user_model.objects.select_related("person_profile")
        .prefetch_related("groups", "user_permissions")
        .order_by("username")
    )
    return render(request, "wohnungsverwaltung/user_account_list.html", {"accounts": accounts})


@user_management_required
def user_account_create(request: HttpRequest) -> HttpResponse:
    form = UserAccountForm(
        request.POST or None,
        actor=request.user,
        initial={"person": _valid_person_id(request.GET.get("person"))},
    )
    if request.method == "POST" and form.is_valid():
        try:
            account = form.save()
        except (IntegrityError, ValidationError):
            form.add_error(
                None,
                "Das Konto konnte nicht gespeichert werden. Bitte prüfen Sie die Angaben.",
            )
        else:
            messages.success(request, "Das Benutzerkonto wurde angelegt.")
            return redirect("verwaltung:user_account_edit", user_id=account.pk)
    return render(
        request,
        "wohnungsverwaltung/user_account_form.html",
        {"form": form, "title": "Benutzerkonto anlegen", "submit_label": "Konto anlegen"},
    )


@user_management_required
def user_account_edit(request: HttpRequest, user_id: int) -> HttpResponse:
    account = get_object_or_404(get_user_model(), pk=user_id)
    form = UserAccountForm(request.POST or None, account=account, actor=request.user)
    if request.method == "POST" and form.is_valid():
        try:
            form.save()
        except (IntegrityError, ValidationError):
            form.add_error(
                None,
                "Das Konto konnte nicht gespeichert werden. Bitte prüfen Sie die Angaben.",
            )
        else:
            messages.success(request, "Das Benutzerkonto wurde aktualisiert.")
            return redirect("verwaltung:user_account_edit", user_id=account.pk)
    return render(
        request,
        "wohnungsverwaltung/user_account_form.html",
        {
            "form": form,
            "account": account,
            "title": "Benutzerkonto bearbeiten",
            "submit_label": "Änderungen speichern",
        },
    )
