import csv
import io
from decimal import Decimal, InvalidOperation
from django.db.models import Case, When, Value, IntegerField, Q

from django.db import transaction
from openpyxl import load_workbook
from rest_framework import filters
from rest_framework.exceptions import ValidationError as DRFValidationError

from .serializers import CustomerSerializer

DEFAULT_COUNTRY_CODE = "Oman (+968)"
MAX_ROWS = 5000
MAX_FILE_SIZE = 5 * 1024 * 1024  # 5 MB

HEADER_ALIASES = {
    "name": {"name", "customer name", "customer", "full name"},
    "mobile_number": {
        "mobile", "mobile no", "mobile number", "mobile no.", "phone",
        "phone no", "phone number", "contact", "contact no", "contact number",
    },
    "opening_due": {
        "opening balance", "opening due", "opening", "opening amount",
        "balance", "opening bal",
    },
}

class CustomerPrioritySearchFilter(filters.SearchFilter):

    def filter_queryset(self, request, queryset, view):
        # Apply normal DRF search filtering first
        queryset = super().filter_queryset(request, queryset, view)

        search_terms = self.get_search_terms(request)

        if not search_terms:
            return queryset

        search_query = " ".join(search_terms)

        # Respect the fields configured in each view
        priority_fields = [
            field
            for field in ("name", "mobile_number", "customer_id")
            if field in view.search_fields
        ]

        conditions = []

        # Match strength: exact > starts with > contains
        match_types = [
            "iexact",
            "istartswith",
            "icontains",
        ]

        for match_priority, lookup in enumerate(match_types):
            for field_priority, field in enumerate(priority_fields):

                conditions.append(
                    When(
                        **{
                            f"{field}__{lookup}": search_query
                        },
                        then=Value(
                            match_priority * len(priority_fields)
                            + field_priority
                        ),
                    )
                )

        return queryset.annotate(
            search_priority=Case(
                *conditions,
                default=Value(
                    len(match_types) * len(priority_fields)
                ),
                output_field=IntegerField(),
            )
        ).order_by("search_priority", "-created_at")


class ImportFileError(Exception):
    """File-level problem (bad format, missing columns, too large...)."""


def _norm_header(value):
    return " ".join(str(value or "").replace("_", " ").strip().lower().split())


def _cell_to_str(value):
    """Excel often stores phone numbers as floats (9.1234567E9) -> clean str."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _read_raw_rows(uploaded_file):
    if uploaded_file.size > MAX_FILE_SIZE:
        raise ImportFileError("File is too large (max 5 MB).")

    filename = (uploaded_file.name or "").lower()

    if filename.endswith(".csv"):
        text = uploaded_file.read().decode("utf-8-sig", errors="replace")
        return [list(r) for r in csv.reader(io.StringIO(text))]

    if filename.endswith((".xlsx", ".xlsm")):
        try:
            wb = load_workbook(uploaded_file, read_only=True, data_only=True)
        except Exception:
            raise ImportFileError("Could not read the Excel file.")
        ws = wb.active
        return [list(r) for r in ws.iter_rows(values_only=True)]

    if filename.endswith(".xls"):
        raise ImportFileError("Old .xls is not supported. Save it as .xlsx or .csv.")

    raise ImportFileError("Unsupported file type. Upload .xlsx or .csv.")


def parse_customer_file(uploaded_file):
    """
    Returns a list of dicts:
      {"row": <sheet row number>, "name": str, "mobile_number": str, "opening_due": str}
    """
    raw = _read_raw_rows(uploaded_file)

    # first non-empty row is the header
    header_idx = next(
        (i for i, r in enumerate(raw) if any(_cell_to_str(c) for c in r)), None
    )
    if header_idx is None:
        raise ImportFileError("The file is empty.")

    column_map = {}  # field -> column index
    for col, cell in enumerate(raw[header_idx]):
        h = _norm_header(cell)
        for field, aliases in HEADER_ALIASES.items():
            if h in aliases and field not in column_map:
                column_map[field] = col

    missing = [f for f in ("name", "mobile_number") if f not in column_map]
    if missing:
        raise ImportFileError(
            "Missing required column(s): "
            + ", ".join("Name" if m == "name" else "Mobile No" for m in missing)
            + ". Expected headers: Name, Mobile No, Opening Balance."
        )

    rows = []
    for i, r in enumerate(raw[header_idx + 1:], start=header_idx + 2):
        if not any(_cell_to_str(c) for c in r):
            continue  # skip blank lines

        def get(field):
            col = column_map.get(field)
            return _cell_to_str(r[col]) if col is not None and col < len(r) else ""

        rows.append(
            {
                "row": i,
                "name": get("name"),
                "mobile_number": get("mobile_number"),
                "opening_due": get("opening_due"),
            }
        )

    if not rows:
        raise ImportFileError("No data rows found.")
    if len(rows) > MAX_ROWS:
        raise ImportFileError(f"Too many rows (max {MAX_ROWS}).")
    return rows


def _clean_mobile(raw, country_code):
    number = "".join(ch for ch in raw if ch.isdigit() or ch == "+")
    if country_code and number.startswith("+"):
        cc_digits = country_code.lstrip("+")
        if number[1:].startswith(cc_digits):
            number = number[1 + len(cc_digits):]
    return number.lstrip("+")


def _parse_amount(raw):
    if not raw:
        return Decimal("0.000")
    try:
        value = Decimal(raw.replace(",", ""))
    except InvalidOperation:
        raise ValueError("Opening balance must be a number.")
    return value.quantize(Decimal("0.001"))


def _flatten_errors(errors):
    out = []
    for field, msgs in errors.items():
        msgs = msgs if isinstance(msgs, (list, tuple)) else [msgs]
        out.append(f"{field}: {' '.join(str(m) for m in msgs)}")
    return out


def import_customers(rows, request, *, organization=None, branches=None,
                     category=None, country_code=None, dry_run=False):
    """
    Each row goes through CustomerSerializer, so all existing validation
    (branch belongs to org, mobile uniqueness, org/branch assignment mixin,
    created_by/updated_by, customer_id generation) is reused.
    Valid rows are saved even if other rows fail. dry_run saves nothing.
    """
    created, errors = 0, []
    seen = set()

    with transaction.atomic():
        for item in rows:
            row_no = item["row"]

            if not item["name"]:
                errors.append({"row": row_no, "errors": ["name: Name is required."]})
                continue

            mobile = _clean_mobile(item["mobile_number"], country_code)
            if not mobile:
                errors.append(
                    {"row": row_no, "errors": ["mobile_number: Mobile number is required."]}
                )
                continue

            key = (country_code, mobile)
            if key in seen:
                errors.append(
                    {"row": row_no, "errors": ["mobile_number: Duplicate of an earlier row in this file."]}
                )
                continue
            seen.add(key)

            try:
                opening = _parse_amount(item["opening_due"])
            except ValueError as e:
                errors.append({"row": row_no, "errors": [f"opening_due: {e}"]})
                continue

            data = {
                "name": item["name"],
                "mobile_number": mobile,
                "opening_due": opening,
            }
            if country_code:
                data["country_code"] = country_code
            if organization:
                data["organization"] = organization.pk
            if branches:
                data["branches"] = [b.pk for b in branches]
            if category:
                data["category"] = category.pk

            serializer = CustomerSerializer(data=data, context={"request": request})
            try:
                if not serializer.is_valid():
                    errors.append({"row": row_no, "errors": _flatten_errors(serializer.errors)})
                    continue
                with transaction.atomic():  # savepoint per row
                    serializer.save()
                created += 1
            except DRFValidationError as exc:
                detail = exc.detail if isinstance(exc.detail, dict) else {"error": exc.detail}
                errors.append({"row": row_no, "errors": _flatten_errors(detail)})
            except Exception as exc:
                errors.append({"row": row_no, "errors": [f"Unexpected error: {exc}"]})

        if dry_run:
            transaction.set_rollback(True)

    return {
        "dry_run": dry_run,
        "total_rows": len(rows),
        "created": created,
        "failed": len(errors),
        "errors": errors,
    }


def build_sample_workbook():
    """Returns the sample .xlsx as bytes (also used by the template endpoint)."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "Customers"
    ws.append(["Name", "Mobile No", "Opening Balance"])
    ws.append(["John Doe", "91234567", 12.500])
    ws.append(["Jane Smith", "99887766", 0])
    ws.append(["Ahmed Ali", "95551234", 150.750])

    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E78")
        cell.alignment = Alignment(horizontal="center")

    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["B"].width = 18
    ws.column_dimensions["C"].width = 20
    for r in range(2, 500):
        ws.cell(r, 2).number_format = "@"      # keep mobile numbers as text
        ws.cell(r, 3).number_format = "0.000"
    for r in (2, 3, 4):
        ws.cell(r, 2).value = str(ws.cell(r, 2).value)
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_sample_csv():
    return (
        "Name,Mobile No,Opening Balance\r\n"
        "John Doe,91234567,12.500\r\n"
        "Jane Smith,99887766,0\r\n"
        "Ahmed Ali,95551234,150.750\r\n"
    ).encode("utf-8-sig")