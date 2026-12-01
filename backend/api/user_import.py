"""Bulk dashboard users for one institution: the Excel template and its import.

Staff onboard a client by filling in one spreadsheet instead of creating each
person on *Users → Add user*. The rows end up exactly where that form puts a
single user: an account with no password of its own (``set_unusable_password``)
linked to the institution with a role, who is then emailed the invitation to
choose a password (:mod:`api.invitations`).

The import runs in two passes, both from the Institution page in the Admin:

1. **Preview.** The uploaded file is read and every row is validated. Nothing
   is written. The operator sees which rows would be created, which skipped
   and why the others are wrong.
2. **Confirm.** The rows that passed are created in one transaction. They are
   not taken from the upload again: the preview hands them back signed
   (:func:`sign_rows`), so what gets created is what the operator saw, and a
   tampered or stale page is refused. They are validated once more, because
   the database may have changed in between (someone created one of those
   accounts by hand, say).

Each row is judged on its own and reported on its own; one bad row never
blocks the rest. What the import will not do is touch an existing account: an
email that already belongs to someone is skipped when that person already has
access to this institution, and is an error otherwise. Giving an existing
account dashboard access stays a deliberate, one-by-one change on the
Institution page.
"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass
from io import BytesIO
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.auth.base_user import BaseUserManager
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models.functions import Lower
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet.datavalidation import DataValidation

from .models import Institution, InstitutionRole, InstitutionUser

User = get_user_model()

SHEET_TITLE = "Usuarios"
INSTRUCTIONS_TITLE = "Instrucciones"

# The template's columns, in Spanish: the sheet is what the client fills in.
HEADERS = ("email", "nombre", "apellido", "rol")

# Header names accepted on upload, lower-cased, mapped to the column they mean.
# The English names cover a sheet someone built from scratch.
HEADER_ALIASES = {
    "email": "email",
    "correo": "email",
    "correo electrónico": "email",
    "nombre": "nombre",
    "first_name": "nombre",
    "first name": "nombre",
    "apellido": "apellido",
    "last_name": "apellido",
    "last name": "apellido",
    "rol": "rol",
    "role": "rol",
}

# What the "rol" column may say. Blank means member: an import is the least
# looked-at way of granting access, so it grants the least by default.
ROLE_VALUES = {
    "admin": InstitutionRole.ADMIN,
    "administrador": InstitutionRole.ADMIN,
    "administradora": InstitutionRole.ADMIN,
    "miembro": InstitutionRole.MEMBER,
    "member": InstitutionRole.MEMBER,
}
DEFAULT_ROLE = InstitutionRole.MEMBER
TEMPLATE_ROLE_CHOICES = ("admin", "miembro")

MAX_ROWS = 500
MAX_FILE_BYTES = 2 * 1024 * 1024

SIGNING_SALT = "api.user_import.preview"
# How long the confirm button of a preview stays valid.
PREVIEW_MAX_AGE_SECONDS = 60 * 60

CREATE = "create"
SKIP = "skip"
ERROR = "error"


class ImportFileError(Exception):
    """The file as a whole cannot be imported (not a row-level problem)."""


@dataclass
class ImportRow:
    """One spreadsheet row and what the import makes of it."""

    row: int
    email: str
    first_name: str
    last_name: str
    role: str
    status: str = CREATE
    message: str = ""

    @property
    def role_label(self) -> str:
        if self.role in InstitutionRole.values:
            return InstitutionRole(self.role).label
        return self.role

    def as_signed(self) -> dict[str, Any]:
        return {
            "row": self.row,
            "email": self.email,
            "first_name": self.first_name,
            "last_name": self.last_name,
            "role": self.role,
        }


# ---------------------------------------------------------------------------
# The template (#309)
# ---------------------------------------------------------------------------


def build_template(institution: Institution) -> bytes:
    """The empty spreadsheet staff hand to a client to list their people."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = SHEET_TITLE
    sheet.append(HEADERS)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for letter, width in zip("ABCD", (36, 22, 22, 14)):
        sheet.column_dimensions[letter].width = width
    sheet.freeze_panes = "A2"

    # A dropdown on the role column, so the usual mistake (a typo in the role)
    # is caught while typing rather than at upload.
    roles = DataValidation(
        type="list",
        formula1='"{}"'.format(",".join(TEMPLATE_ROLE_CHOICES)),
        allow_blank=True,
        showErrorMessage=True,
        errorTitle="Rol no válido",
        error="Elegí admin o miembro.",
    )
    sheet.add_data_validation(roles)
    roles.add(f"D2:D{MAX_ROWS + 1}")

    notes = workbook.create_sheet(INSTRUCTIONS_TITLE)
    notes.column_dimensions["A"].width = 100
    for line in (
        f"Personas con acceso al panel de {institution}",
        "",
        "Completá una fila por persona en la hoja «Usuarios».",
        "email: obligatorio. Es el correo con el que va a ingresar al panel.",
        "nombre y apellido: opcionales.",
        "rol: «admin» puede registrar acciones en el panel; «miembro» solo lo "
        "consulta. Si lo dejás vacío, queda como miembro.",
        "",
        "Cada persona recibe un correo para crear su propia contraseña. "
        "Nadie más la conoce.",
        f"Hasta {MAX_ROWS} personas por archivo.",
    ):
        notes.append([line])
    notes["A1"].font = Font(bold=True)

    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Reading and validating an upload (#310)
# ---------------------------------------------------------------------------


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def read_rows(uploaded_file) -> list[dict[str, Any]]:
    """The non-empty rows of an uploaded .xlsx, keyed by template column.

    Raises :class:`ImportFileError` for anything that makes the file as a
    whole unusable: too big, not an .xlsx, no ``email`` column, too many rows.
    """
    if uploaded_file.size > MAX_FILE_BYTES:
        raise ImportFileError(
            f"The file is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB."
        )
    try:
        workbook = load_workbook(uploaded_file, read_only=True, data_only=True)
    except (InvalidFileException, zipfile.BadZipFile, KeyError, OSError, ValueError):
        raise ImportFileError(
            "The file could not be read as an Excel workbook (.xlsx). Start "
            "from the downloaded template."
        ) from None

    try:
        sheet = (
            workbook[SHEET_TITLE]
            if SHEET_TITLE in workbook.sheetnames
            else workbook.worksheets[0]
        )
        lines = sheet.iter_rows(values_only=True)
        header = next(lines, None) or ()
        columns: dict[str, int] = {}
        for index, name in enumerate(header):
            key = HEADER_ALIASES.get(_cell_text(name).lower())
            if key is not None and key not in columns:
                columns[key] = index
        if "email" not in columns:
            raise ImportFileError(
                "The first row must hold the column names, and one of them "
                "must be “email”. Start from the downloaded template."
            )

        rows: list[dict[str, Any]] = []
        for number, values in enumerate(lines, start=2):
            cells = {
                key: _cell_text(values[index] if index < len(values) else None)
                for key, index in columns.items()
            }
            if not any(cells.values()):
                continue
            if len(rows) == MAX_ROWS:
                raise ImportFileError(
                    f"The file has more than {MAX_ROWS} people. Split it into "
                    "several files."
                )
            rows.append(
                {
                    "row": number,
                    "email": cells.get("email", ""),
                    "first_name": cells.get("nombre", ""),
                    "last_name": cells.get("apellido", ""),
                    "role": cells.get("rol", ""),
                }
            )
    finally:
        workbook.close()

    if not rows:
        raise ImportFileError("The file has no people in it.")
    return rows


def _name_max_length() -> int:
    # AbstractUser's own value; the fallback only satisfies the type checker.
    return User._meta.get_field("first_name").max_length or 150


def validate_rows(
    institution: Institution, raw_rows: list[dict[str, Any]]
) -> list[ImportRow]:
    """Judges each row against the database and against the rest of the file.

    ``raw_rows`` come from :func:`read_rows` (role as typed) or back from a
    signed preview (role already resolved); both shapes are accepted.
    """
    name_limit = _name_max_length()
    results: list[ImportRow] = []
    for raw in raw_rows:
        email = BaseUserManager.normalize_email(_cell_text(raw.get("email")))
        role_text = _cell_text(raw.get("role")).lower()
        result = ImportRow(
            row=int(raw["row"]),
            email=email,
            first_name=_cell_text(raw.get("first_name")),
            last_name=_cell_text(raw.get("last_name")),
            role=ROLE_VALUES.get(role_text, role_text) if role_text else DEFAULT_ROLE,
        )
        results.append(result)

        if not email:
            result.status, result.message = ERROR, "The email is missing."
            continue
        try:
            validate_email(email)
        except ValidationError:
            result.status, result.message = ERROR, "This is not a valid email."
            continue
        if result.role not in InstitutionRole.values:
            result.status = ERROR
            result.message = (
                f"Unknown role “{raw.get('role')}”. Use “admin” or “miembro”."
            )
            continue
        if len(result.first_name) > name_limit or len(result.last_name) > name_limit:
            result.status = ERROR
            result.message = f"Names can be at most {name_limit} characters long."

    # Repeated emails: the first valid occurrence wins, the others are errors.
    seen: dict[str, int] = {}
    for result in results:
        if result.status != CREATE:
            continue
        key = result.email.lower()
        if key in seen:
            result.status = ERROR
            result.message = f"Repeated: the same email is on row {seen[key]}."
        else:
            seen[key] = result.row

    existing = {
        user._email_key: user
        for user in User.objects.annotate(_email_key=Lower("email"))
        .filter(_email_key__in=list(seen))
        .select_related("institution_user__institution")
    }
    for result in results:
        if result.status != CREATE:
            continue
        user = existing.get(result.email.lower())
        if user is None:
            continue
        link = getattr(user, "institution_user", None)
        if link is not None and link.institution_id == institution.pk:
            result.status = SKIP
            result.message = "Already has access to this institution's dashboard."
        elif link is not None:
            result.status = ERROR
            result.message = (
                f"This email already has access to another institution "
                f"({link.institution}). A user can belong to only one."
            )
        else:
            result.status = ERROR
            result.message = (
                "An account with this email already exists. Give it access "
                "from the Dashboard users section of this page instead."
            )
    return results


def summarize(rows: list[ImportRow]) -> dict[str, int]:
    counts = {CREATE: 0, SKIP: 0, ERROR: 0}
    for row in rows:
        counts[row.status] += 1
    return counts


# ---------------------------------------------------------------------------
# From preview to confirm
# ---------------------------------------------------------------------------


def sign_rows(institution: Institution, rows: list[ImportRow]) -> str:
    """The preview's rows to create, signed for the confirm step."""
    return signing.dumps(
        {
            "institution": institution.pk,
            "rows": [row.as_signed() for row in rows if row.status == CREATE],
        },
        salt=SIGNING_SALT,
        compress=True,
    )


def load_signed_rows(token: str, institution: Institution) -> list[dict[str, Any]]:
    """The rows a preview signed, or :class:`signing.BadSignature`.

    Expiry raises :class:`signing.SignatureExpired`, a subclass, so one
    ``except BadSignature`` covers a stale page as well as an altered one. A
    token minted for another institution is refused the same way.
    """
    data = signing.loads(token, salt=SIGNING_SALT, max_age=PREVIEW_MAX_AGE_SECONDS)
    if data.get("institution") != institution.pk:
        raise signing.BadSignature("Preview belongs to another institution.")
    return list(data.get("rows", []))


def create_users(
    institution: Institution, raw_rows: list[dict[str, Any]]
) -> tuple[list[ImportRow], list[Any]]:
    """Re-validates the confirmed rows and creates the valid ones atomically.

    Returns every row with its final status and the users created. Either all
    of them are created or, if the database refuses one, none.
    """
    with transaction.atomic():
        rows = validate_rows(institution, raw_rows)
        created = []
        for row in rows:
            if row.status != CREATE:
                continue
            # Built by hand rather than through ``create_user``, whose
            # signature the type stubs take from Django's username-based
            # manager. The email is already normalized by ``validate_rows``.
            user = User(
                email=row.email,
                first_name=row.first_name,
                last_name=row.last_name,
            )
            user.set_unusable_password()
            user.save()
            InstitutionUser.objects.create(
                user=user, institution=institution, role=row.role
            )
            created.append(user)
    return rows, created
