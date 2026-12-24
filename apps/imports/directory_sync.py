"""Keep an organization's accounts in step with a directory (issue #57).

The directory decides the names, the department and who is staff. It never
takes the admin role away, and it only switches off accounts it created, or
changes the address of.
"""

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import DatabaseError, transaction

from apps.accounts.models import User
from apps.inbox.ingest import get_or_create_requester

from .base import ImportReport, fitting_id
from .directories import DirectoryError
from .models import ExternalRecord

SOURCES = ("entra", "ldap")
RANK = {"customer": 0, "agent": 1, "admin": 2}
#: Fewer accounts than this may always go at once.
SMALL = 5


def sync(source, people, organization, *, deactivate_missing=False, allow_many=False):
    """Create and update the accounts of *people*. Returns the report. The
    caller holds the transaction."""
    if deactivate_missing and not people:
        raise DirectoryError("The directory listed nobody, so nothing was changed.")
    report, seen = ImportReport(), set()
    records = ExternalRecord.objects.filter(organization=organization, source=source, model="user")
    for person in people:
        # Also when the row has an error: they are not missing.
        seen.add(fitting_id(person.id))
        try:
            with transaction.atomic():
                report.count(_sync_person(person, records, organization, source))
        except (ValueError, ValidationError, DatabaseError) as exc:
            report.add_error(person.email, exc)
    if deactivate_missing:
        _deactivate(records.exclude(external_id__in=seen), records, report, allow_many)
    return report


def account_for(directory_id):
    """The account a directory sync created for the person with this id there.
    None for one that was here before or has a password of its own."""
    made = ExternalRecord.objects.filter(
        source__in=SOURCES,
        model="user",
        external_id__iexact=fitting_id(directory_id),
        created=True,
    )
    users = User.objects.filter(pk__in=made.values("object_id"))
    if len(users) != 1 or users[0].has_usable_password():
        return None
    return users[0]


def _directory_account(person, records, email):
    """The link and the account a directory person already has here, either may be None."""
    record = records.filter(external_id=fitting_id(person.id)).first()
    user = User.objects.filter(pk=record.object_id).first() if record else None
    holder = User.objects.filter(email__iexact=email).first()
    if user is None:
        user = holder
        if user is not None and records.filter(object_id=user.pk).exists():
            raise ValueError("another account in the directory has the same address")
    elif holder is not None and holder != user:
        raise ValueError(f"the address belongs to {holder.username} here")
    return record, user


def _link_directory_record(person, organization, source, user, record, is_new, email):
    """Tie the account to the person in the directory, so a later sync finds it."""
    if record is None or record.object_id != user.pk:
        record, _ = ExternalRecord.objects.update_or_create(
            organization=organization,
            source=source,
            external_id=fitting_id(person.id),
            model="user",
            defaults={"object_id": user.pk, "created": is_new, "deactivated": False},
        )
    if user.email.lower() != email and not record.created:
        # Some directories let people edit their own address, and an account's
        # mail goes there.
        raise ValueError(f"the address of {user.username} was changed; change it here by hand")
    return record


def _directory_values(user, person, record, email):
    """What the directory says about the account."""
    return {
        "email": email,
        "first_name": person.first_name[:150],
        "last_name": person.last_name[:150],
        "department": person.department[:100],
        "role": _role(user, person.role, ours=record.created),
    }


def _reactivate_directory_account(record, values, changed):
    """Switch an account back on that an earlier sync switched off."""
    # They are back. Somebody switched off here by hand stays off.
    record.deactivated = False
    record.save(update_fields=["deactivated"])
    values["is_active"] = True
    changed.append("is_active")


def _save_directory_changes(user, values, changed):
    """Write only the fields that changed."""
    for name in changed:
        setattr(user, name, values[name])
    if changed:
        user.save(update_fields=[*changed, "updated_at"])


def _sync_person(person, records, organization, source):
    email = person.email.strip().lower()
    validate_email(email)
    record, user = _directory_account(person, records, email)
    if user is not None and user.organization_id != organization.pk:
        raise ValueError("the account is in another organization")

    is_new = user is None
    if is_new:
        user = get_or_create_requester(email, organization=organization)
    record = _link_directory_record(person, organization, source, user, record, is_new, email)
    values = _directory_values(user, person, record, email)
    # What the directory leaves empty may have been filled in here.
    changed = [name for name, value in values.items() if value and getattr(user, name) != value]
    if record.deactivated:
        _reactivate_directory_account(record, values, changed)
    _save_directory_changes(user, values, changed)
    if is_new:
        return "created"
    return "updated" if changed else "skipped"


def _role(user, wanted, *, ours):
    """An admin stays one. An agent the sync did not create stays one as well:
    they may not be in the directory's group for a reason."""
    if wanted is None or user.role == "admin":
        return user.role
    if not ours and RANK[wanted] < RANK[user.role]:
        return user.role
    return wanted


def _deactivate(missing, records, report, allow_many):
    ours = records.filter(created=True, deactivated=False).count()
    gone = {row.object_id: row for row in missing.filter(created=True, deactivated=False)}
    users = list(User.objects.filter(pk__in=gone, is_active=True))
    if len(users) >= SMALL and len(users) * 2 > ours and not allow_many:
        raise DirectoryError(
            f"{len(users)} of {ours} accounts are missing from the directory, which looks like "
            "a mistake, so nothing was changed. If it is right, run it with --allow-many."
        )
    for user in users:
        others = User.objects.filter(role="admin", is_active=True).exclude(pk=user.pk)
        if user.role == "admin" and not others.exists():
            report.add_error(user.email, "not switched off: this is the last admin")
            continue
        user.is_active = False
        user.save(update_fields=["is_active", "updated_at"])
        ExternalRecord.objects.filter(pk=gone[user.pk].pk).update(deactivated=True)
        report.count("deactivated")
