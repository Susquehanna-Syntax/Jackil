import csv
import hashlib
from dataclasses import dataclass, field
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.management.base import CommandError

from apps.tenancy.models import Organization


@dataclass
class ImportReport:
    created: int = 0
    updated: int = 0
    skipped: int = 0
    deactivated: int = 0
    #: (which row, what is wrong with it)
    errors: list[tuple[str, str]] = field(default_factory=list)

    def count(self, outcome):
        setattr(self, outcome, getattr(self, outcome) + 1)

    def add_error(self, row, error):
        if isinstance(error, ValidationError):
            error = " ".join(error.messages)
        self.errors.append((str(row), str(error)))

    def write(self, out):
        gone = f" deactivated={self.deactivated}" if self.deactivated else ""
        out.write(
            f"created={self.created} updated={self.updated} "
            f"skipped={self.skipped}{gone} errors={len(self.errors)}"
        )
        for row, message in self.errors:
            out.write(f"{row}: {message}")


def organization_named(slug):
    """The organization with *slug*; the default one without."""
    if not slug:
        return Organization.default()
    organization = Organization.objects.filter(slug=slug).first()
    if organization is None:
        raise CommandError(f"There is no organization {slug}.")
    return organization


def fitting_id(value):
    """*value* as it fits into ExternalRecord.external_id."""
    if len(value) <= 100:
        return value
    return hashlib.sha256(value.encode()).hexdigest()


def read_csv_rows(path, required, expected):
    """Read a CSV after checking its header, returning numbered data rows."""
    try:
        stream = Path(path).open(newline="", encoding="utf-8-sig")
    except OSError as exc:
        raise CommandError(f"Could not read CSV {path}: {exc}") from exc

    with stream:
        try:
            reader = csv.DictReader(stream)
            headers = [header.strip() for header in (reader.fieldnames or [])]
            reader.fieldnames = headers
            missing = [column for column in required if column not in headers]
            if missing:
                raise CommandError(
                    f"Missing required CSV column(s): {', '.join(missing)}. "
                    f"Expected columns: {', '.join(expected)}."
                )
            return [(reader.line_num, dict(row)) for row in reader]
        except (csv.Error, UnicodeDecodeError) as exc:
            raise CommandError(f"Could not parse CSV {path}: {exc}") from exc
