import json
from datetime import date

from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.core.validators import validate_email
from django.db import DatabaseError, transaction

from apps.accounts.models import Department, User
from apps.inbox.ingest import get_or_create_requester
from apps.items.forms import parse_attributes
from apps.items.models import Item, ItemKind
from apps.tenancy.access import STAFF_ROLES, staff_of

from .base import ImportReport, fitting_id, read_csv_rows
from .models import ExternalRecord

SOURCE = "csv"
CONTACT_COLUMNS = ("email", "first_name", "last_name", "phone")
ITEM_COLUMNS = (
    "name",
    "owner_email",
    "department",
    "vendor",
    "warranty_end",
    "notes",
    "attributes",
    "vigil_host_id",
)


def _value(row, column):
    value = row.get(column, "")
    return value.strip() if isinstance(value, str) else ""


def _check_row_shape(row):
    if None in row:
        raise ValueError("Row has more values than the CSV header.")


def _record(organization, external_id, instance, *, created):
    """Remember that the row is *instance*."""
    record, new = ExternalRecord.objects.get_or_create(
        organization=organization,
        source=SOURCE,
        external_id=fitting_id(external_id),
        model=instance._meta.model_name,
        defaults={"object_id": instance.pk, "created": created},
    )
    if not new and record.object_id != instance.pk:
        # The one from last time was deleted since.
        record.object_id, record.created = instance.pk, created
        record.save()


def _fill_blank(instance, values):
    changed = []
    for field_name, value in values.items():
        if value and not getattr(instance, field_name):
            setattr(instance, field_name, value)
            changed.append(field_name)
    return changed


def _save_user(user, changed):
    user.full_clean()
    user.save(update_fields=[*changed, "updated_at"])


def _import_contact(row, department, organization):
    _check_row_shape(row)
    email = _value(row, "email").lower()
    if not email:
        raise ValueError("email is required")
    validate_email(email)
    known = User.objects.filter(email__iexact=email).first()
    if known is not None and known.role in STAFF_ROLES:
        return "skipped"
    if known is not None and known.organization_id != organization.pk:
        raise ValueError(f"{email} is a contact of another organization")

    values = {name: _value(row, name) for name in ("first_name", "last_name", "phone")}
    values["department"] = department.strip()
    user = known or get_or_create_requester(email, organization=organization)
    changed = _fill_blank(user, values)
    if changed:
        user.full_clean()
        user.save(update_fields=[*changed, "updated_at"])
    _record(organization, email, user, created=known is None)
    if known is None:
        return "created"
    return "updated" if changed else "skipped"


def _import_rows(rows, import_row, dry_run):
    """Run *import_row* on each row; a bad one is reported and changes nothing."""
    report = ImportReport()
    with transaction.atomic():
        for number, row in rows:
            try:
                with transaction.atomic():
                    outcome = import_row(row)
            except (ValueError, ValidationError, DatabaseError) as exc:
                report.add_error(f"row {number}", exc)
            else:
                report.count(outcome)
        if dry_run:
            transaction.set_rollback(True)
    return report


def import_contacts(path, organization, department="", dry_run=False):
    rows = read_csv_rows(path, required=("email",), expected=CONTACT_COLUMNS)
    return _import_rows(rows, lambda row: _import_contact(row, department, organization), dry_run)


def _attributes(raw):
    """``Key: value`` lines, or a JSON object of them."""
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return parse_attributes(raw)
    if not isinstance(value, dict):
        raise ValueError("attributes must be a JSON object or Key: value lines")
    return value


def _item_values(row, organization):
    """What the row says about the item. An empty cell says nothing."""
    values = {name: _value(row, name) for name in ("vendor", "notes", "vigil_host_id")}
    if raw := _value(row, "warranty_end"):
        try:
            values["warranty_end"] = date.fromisoformat(raw)
        except ValueError as exc:
            raise ValueError("warranty_end must use YYYY-MM-DD") from exc
    if email := _value(row, "owner_email"):
        values["owner"] = staff_of(organization).filter(email__iexact=email).first()
        if values["owner"] is None:
            raise ValueError(f"Unknown owner_email: {email}")
    if name := _value(row, "department"):
        values["department"] = Department.objects.for_org(organization).filter(name=name).first()
        if values["department"] is None:
            raise ValueError(f"Unknown department: {name}")
    if raw := _value(row, "attributes"):
        values["attributes"] = _attributes(raw)
    return {name: value for name, value in values.items() if value}


def _import_item(row, kind, organization):
    _check_row_shape(row)
    name = _value(row, "name")
    if not name:
        raise ValueError("name is required")
    values = _item_values(row, organization)
    item = Item.objects.for_org(organization).filter(kind=kind, name=name).first()
    is_new = item is None
    item = item or Item(name=name, kind=kind, organization=organization)
    changed = [field for field, value in values.items() if getattr(item, field) != value]
    if is_new or changed:
        for field in changed:
            setattr(item, field, values[field])
        item.full_clean()
        item.save()
    _record(organization, f"{kind.slug}:{name}", item, created=is_new)
    if is_new:
        return "created"
    return "updated" if changed else "skipped"


def import_items(path, organization, kind_slug, dry_run=False):
    rows = read_csv_rows(path, required=("name",), expected=ITEM_COLUMNS)
    kind = ItemKind.objects.for_org(organization).filter(slug=kind_slug).first()
    if kind is None:
        raise CommandError(f"Unknown item kind slug: {kind_slug}")
    return _import_rows(rows, lambda row: _import_item(row, kind, organization), dry_run)
