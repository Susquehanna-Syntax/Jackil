from django.test import SimpleTestCase

from apps.customfields.service import clean_field_values


class Field:
    def __init__(self, key, label, field_type="text", required=False, choices=None):
        self.key = key
        self.label = label
        self.field_type = field_type
        self.required = required
        self.choice_list = choices or []


class Form:
    def __init__(self, *fields):
        self.fields = fields

    def ordered_fields(self):
        return self.fields


class CleanFieldValuesPinnedTests(SimpleTestCase):
    def clean(self, fields, post_data):
        return clean_field_values(Form(*fields), post_data)

    def test_raw_cleaning_and_required_errors_are_unchanged(self):
        name = Field("name", "Name", required=True)
        urgent = Field("urgent", "Urgent", field_type="checkbox", required=True)
        notes = Field("notes", "Notes", field_type="textarea")
        values, errors = self.clean(
            [name, urgent, notes],
            {"cf_name": "  Ada  ", "cf_urgent": "", "cf_notes": None},
        )
        self.assertEqual(values, {name: "Ada", urgent: "", notes: ""})
        self.assertEqual(errors, {"Urgent": "This field is required."})

        values, errors = self.clean([urgent], {"cf_urgent": "off"})
        self.assertEqual(values, {urgent: "on"})
        self.assertEqual(errors, {})

    def test_typed_values_keep_their_exact_results_and_errors(self):
        cases = [
            (Field("number", "Number", field_type="number"), " 3 ", "3", None),
            (Field("number", "Number", field_type="number"), "NaN", "NaN", "Enter a number."),
            (
                Field("number", "Number", field_type="number"),
                "Infinity",
                "Infinity",
                "Enter a number.",
            ),
            (
                Field("number", "Number", field_type="number"),
                "not-a-number",
                "not-a-number",
                "Enter a number.",
            ),
            (
                Field("choice", "Choice", field_type="dropdown", choices=["macOS", "Windows"]),
                "macOS",
                "macOS",
                None,
            ),
            (
                Field("choice", "Choice", field_type="dropdown", choices=["macOS", "Windows"]),
                "Haiku",
                "Haiku",
                "Pick one of the listed options.",
            ),
            (Field("date", "Date", field_type="date"), "2026-12-01", "2026-12-01", None),
            (
                Field("date", "Date", field_type="date"),
                "31/31/2026",
                "31/31/2026",
                "Enter a date as YYYY-MM-DD.",
            ),
        ]
        for field, raw, cleaned, message in cases:
            with self.subTest(field=field.field_type, raw=raw):
                values, errors = self.clean([field], {f"cf_{field.key}": raw})
                self.assertEqual(values, {field: cleaned})
                self.assertEqual(errors, {} if message is None else {field.label: message})

    def test_errors_follow_field_order_and_invalid_values_are_retained(self):
        number = Field("number", "Number", field_type="number")
        choice = Field("choice", "Choice", field_type="dropdown", choices=["one"])
        date = Field("date", "Date", field_type="date")
        required = Field("required", "Required", required=True)
        values, errors = self.clean(
            [number, choice, date, required],
            {"cf_number": "bad", "cf_choice": "two", "cf_date": "bad"},
        )
        self.assertEqual(list(errors), ["Number", "Choice", "Date", "Required"])
        self.assertEqual(
            errors,
            {
                "Number": "Enter a number.",
                "Choice": "Pick one of the listed options.",
                "Date": "Enter a date as YYYY-MM-DD.",
                "Required": "This field is required.",
            },
        )
        self.assertEqual(values[number], "bad")
        self.assertEqual(values[choice], "two")
        self.assertEqual(values[date], "bad")
        self.assertEqual(values[required], "")
