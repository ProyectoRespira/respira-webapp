"""Bulk dashboard users from Excel on the Institution admin (#309, #310)."""

from __future__ import annotations

import re
import zipfile
from io import BytesIO
from unittest import mock

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core import mail, signing
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from openpyxl import Workbook, load_workbook

from . import user_import
from .models import Institution, InstitutionRole, InstitutionUser

User = get_user_model()

PASSWORD = "S3ed!Pass99"


def xlsx(rows, headers=user_import.HEADERS, sheet_title=user_import.SHEET_TITLE):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_title
    if headers is not None:
        sheet.append(list(headers))
    for row in rows:
        sheet.append(list(row))
    buffer = BytesIO()
    workbook.save(buffer)
    return SimpleUploadedFile(
        "usuarios.xlsx",
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def repack(upload, replace=None, add=None):
    """``upload`` with some parts of its ZIP replaced or added."""
    replace = replace or {}
    source = zipfile.ZipFile(BytesIO(upload.read()))
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as target:
        for entry in source.infolist():
            target.writestr(entry, replace.get(entry.filename, source.read(entry)))
        for name, data in (add or {}).items():
            target.writestr(name, data)
    return SimpleUploadedFile("usuarios.xlsx", buffer.getvalue())


# Invitations go out inline, so they are in `mail.outbox` when the request
# returns; BackgroundInvitationTests covers the deferred path.
@override_settings(ACCOUNT_EMAILS_IN_BACKGROUND=False)
class ImportTestBase(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_superuser(
            email="admin@example.com", password=PASSWORD
        )
        self.client.force_login(self.superuser)
        self.institution = Institution.objects.create(legal_name="Industria Ejemplo")
        self.other = Institution.objects.create(legal_name="Colegio Vecino")
        self.import_url = reverse(
            "admin:api_institution_import_users", args=[self.institution.pk]
        )
        self.template_url = reverse(
            "admin:api_institution_users_template", args=[self.institution.pk]
        )
        self.change_url = reverse(
            "admin:api_institution_change", args=[self.institution.pk]
        )

    def upload(self, rows, **kwargs):
        return self.client.post(self.import_url, {"file": xlsx(rows, **kwargs)})

    def preview_rows(self, response):
        return {
            row.email or f"row{row.row}": row
            for row in response.context["preview"]["rows"]
        }

    def confirm(self, response, send_invitations=True):
        data = {"rows": response.context["confirm_form"].initial["rows"]}
        if send_invitations:
            data["send_invitations"] = "on"
        # The invitations are queued on commit, which a TestCase never reaches.
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.import_url, data, follow=True)


class TemplateDownloadTests(ImportTestBase):
    def test_template_has_the_columns_and_a_role_dropdown(self):
        response = self.client.get(self.template_url)

        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment;", response["Content-Disposition"])
        self.assertIn(
            "usuarios-industria-ejemplo.xlsx", response["Content-Disposition"]
        )
        workbook = load_workbook(BytesIO(response.content))
        sheet = workbook[user_import.SHEET_TITLE]
        self.assertEqual(
            [cell.value for cell in sheet[1]], ["email", "nombre", "apellido", "rol"]
        )
        self.assertEqual(sheet.max_row, 1, "The template must not carry sample rows.")
        validations = sheet.data_validations.dataValidation
        self.assertEqual(len(validations), 1)
        self.assertEqual(validations[0].formula1, '"admin,miembro"')
        self.assertIn(user_import.INSTRUCTIONS_TITLE, workbook.sheetnames)

    def test_the_downloaded_template_imports_once_filled_in(self):
        content = self.client.get(self.template_url).content
        workbook = load_workbook(BytesIO(content))
        workbook[user_import.SHEET_TITLE].append(
            ["ana@industria.example", "Ana", "", "admin"]
        )
        buffer = BytesIO()
        workbook.save(buffer)

        response = self.client.post(
            self.import_url,
            {"file": SimpleUploadedFile("filled.xlsx", buffer.getvalue())},
        )

        self.assertEqual(response.context["preview"]["counts"][user_import.CREATE], 1)

    def test_change_page_links_to_template_and_import(self):
        response = self.client.get(self.change_url)

        self.assertContains(response, self.template_url)
        self.assertContains(response, self.import_url)


class PreviewTests(ImportTestBase):
    def test_preview_writes_nothing(self):
        response = self.upload([["ana@industria.example", "Ana", "Pérez", "admin"]])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["preview"]["counts"][user_import.CREATE], 1)
        self.assertFalse(User.objects.filter(email="ana@industria.example").exists())
        self.assertEqual(len(mail.outbox), 0)
        self.assertContains(response, "Create 1 user(s)")

    def test_each_row_is_judged_on_its_own(self):
        InstitutionUser.objects.create(
            user=User.objects.create_user(email="ya@industria.example", password=None),
            institution=self.institution,
        )
        InstitutionUser.objects.create(
            user=User.objects.create_user(email="otra@colegio.example", password=None),
            institution=self.other,
        )
        User.objects.create_user(email="staff@respira.example", password=PASSWORD)

        response = self.upload(
            [
                ["ok@industria.example", "Ok", "", ""],
                ["Mayus@Industria.Example", "", "", "Miembro"],
                ["", "Sin", "correo", "admin"],
                ["no-es-un-correo", "", "", ""],
                ["rol@industria.example", "", "", "jefe"],
                ["OK@industria.example", "Repetido", "", ""],
                ["YA@industria.example", "", "", ""],
                ["otra@colegio.example", "", "", ""],
                ["staff@respira.example", "", "", ""],
                ["largo@industria.example", "x" * 200, "", ""],
            ]
        )

        rows = response.context["preview"]["rows"]
        statuses = [(row.row, row.status) for row in rows]
        self.assertEqual(
            statuses,
            [
                (2, "create"),
                (3, "create"),
                (4, "error"),
                (5, "error"),
                (6, "error"),
                (7, "error"),
                (8, "skip"),
                (9, "error"),
                (10, "error"),
                (11, "error"),
            ],
        )
        by_row = {row.row: row for row in rows}
        self.assertEqual(by_row[2].role, InstitutionRole.MEMBER, "Blank role is member")
        self.assertEqual(by_row[3].role, InstitutionRole.MEMBER)
        self.assertEqual(by_row[3].email, "Mayus@industria.example")
        self.assertIn("missing", by_row[4].message)
        self.assertIn("not a valid email", by_row[5].message)
        self.assertIn("Unknown role", by_row[6].message)
        self.assertIn("row 2", by_row[7].message)
        self.assertIn("Already has access", by_row[8].message)
        self.assertIn("Colegio Vecino", by_row[9].message)
        self.assertIn("already exists", by_row[10].message)
        self.assertIn("at most", by_row[11].message)

    def test_an_email_longer_than_the_column_is_a_row_error(self):
        # Valid for `validate_email` (up to 320), too long for the 254 column.
        email = f"{'a' * 64}@{'b' * 63}.{'c' * 63}.{'d' * 63}.example"
        self.assertGreater(len(email), 254)

        response = self.upload([[email, "", "", ""], ["ok@industria.example"]])

        rows = response.context["preview"]["rows"]
        self.assertEqual([row.status for row in rows], ["error", "create"])
        self.assertIn("at most 254", rows[0].message)

    def test_english_headers_in_any_order_are_accepted(self):
        response = self.upload(
            [["member", "Ana", "ana@industria.example"]],
            headers=["Role", "First name", "Email"],
        )

        row = response.context["preview"]["rows"][0]
        self.assertEqual(
            (row.email, row.first_name, row.role, row.status),
            ("ana@industria.example", "Ana", InstitutionRole.MEMBER, "create"),
        )

    def test_blank_rows_are_ignored(self):
        response = self.upload(
            [["", "", "", ""], ["ana@industria.example", "", "", ""], [None, None]]
        )

        self.assertEqual(len(response.context["preview"]["rows"]), 1)
        self.assertEqual(response.context["preview"]["rows"][0].row, 3)


class FileErrorTests(ImportTestBase):
    def assertFileError(self, response, text):
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["preview"])
        self.assertIn(text, " ".join(response.context["upload_form"].errors["file"]))

    def test_not_an_xlsx(self):
        response = self.client.post(
            self.import_url,
            {
                "file": SimpleUploadedFile(
                    "usuarios.xlsx", b"email,nombre\na@b.example,A"
                )
            },
        )
        self.assertFileError(response, "could not be read")

    def test_wrong_extension(self):
        response = self.client.post(
            self.import_url, {"file": SimpleUploadedFile("usuarios.csv", b"x")}
        )
        self.assertFileError(response, "extension")

    def test_no_email_column(self):
        response = self.upload([["Ana"]], headers=["nombre"])
        self.assertFileError(response, "“email”")

    def test_empty(self):
        response = self.upload([])
        self.assertFileError(response, "no people")

    def test_damaged_sheet_xml(self):
        upload = repack(
            xlsx([["ana@industria.example", "", "", ""]]),
            replace={"xl/worksheets/sheet1.xml": b"<worksheet><sheetData><row><c"},
        )
        response = self.client.post(self.import_url, {"file": upload})
        self.assertFileError(response, "could not be read")

    def test_a_file_that_expands_too_much(self):
        # Compresses to a few kilobytes, unpacks past the limit.
        padding = b" " * (user_import.MAX_EXPANDED_BYTES + 1)
        upload = repack(
            xlsx([["ana@industria.example", "", "", ""]]),
            add={"xl/padding.xml": padding},
        )
        self.assertLess(upload.size, user_import.MAX_FILE_BYTES)

        with mock.patch.object(user_import, "load_workbook") as load_workbook:
            response = self.client.post(self.import_url, {"file": upload})

        self.assertFileError(response, "once opened")
        load_workbook.assert_not_called()

    def test_too_many_rows(self):
        with mock.patch.object(user_import, "MAX_ROWS", 2):
            response = self.upload([[f"p{i}@industria.example"] for i in range(3)])
        self.assertFileError(response, "more than 2")


class ConfirmTests(ImportTestBase):
    def test_creates_users_links_and_sends_invitations(self):
        preview = self.upload(
            [
                ["ana@industria.example", "Ana", "Pérez", "admin"],
                ["beto@industria.example", "Beto", "", "miembro"],
                ["malo", "", "", ""],
            ]
        )

        response = self.confirm(preview)

        self.assertRedirects(response, self.change_url)
        ana = User.objects.get(email="ana@industria.example")
        beto = User.objects.get(email="beto@industria.example")
        self.assertFalse(ana.has_usable_password())
        self.assertEqual((ana.first_name, ana.last_name), ("Ana", "Pérez"))
        self.assertEqual(ana.institution_user.institution, self.institution)
        self.assertEqual(ana.institution_user.role, InstitutionRole.ADMIN)
        self.assertEqual(beto.institution_user.role, InstitutionRole.MEMBER)
        self.assertFalse(ana.is_staff)
        self.assertEqual(
            sorted(message.to[0] for message in mail.outbox),
            ["ana@industria.example", "beto@industria.example"],
        )
        self.assertRegex(mail.outbox[0].body, re.compile(r"modo=crear&uid=\S+&token="))
        self.assertContains(response, "2 dashboard user(s) created.")
        self.assertContains(response, "Sending the invitation to 2 user(s).")
        self.assertTrue(
            LogEntry.objects.filter(
                object_id=str(self.institution.pk),
                change_message__contains="Imported 2 dashboard user(s)",
            ).exists()
        )
        self.assertTrue(
            LogEntry.objects.filter(
                user=self.superuser,
                object_id=str(self.institution.pk),
                change_message="Sent the dashboard invitation to 2 imported user(s).",
            ).exists()
        )

    def test_without_invitations(self):
        preview = self.upload([["ana@industria.example", "", "", ""]])

        response = self.confirm(preview, send_invitations=False)

        self.assertTrue(User.objects.filter(email="ana@industria.example").exists())
        self.assertEqual(len(mail.outbox), 0)
        self.assertContains(response, "No invitations were sent.")

    def test_rows_are_validated_again_on_confirm(self):
        preview = self.upload(
            [
                ["ana@industria.example", "", "", ""],
                ["beto@industria.example", "", "", ""],
            ]
        )
        # Someone creates Ana by hand between the preview and the confirm.
        User.objects.create_user(email="ANA@industria.example", password=PASSWORD)

        response = self.confirm(preview)

        self.assertEqual(
            User.objects.filter(email__iexact="ana@industria.example").count(), 1
        )
        self.assertTrue(
            InstitutionUser.objects.filter(
                user__email="beto@industria.example"
            ).exists()
        )
        self.assertContains(response, "Row 2 (ana@industria.example) was not created")
        self.assertEqual([m.to for m in mail.outbox], [["beto@industria.example"]])

    def test_a_failed_email_keeps_the_users(self):
        preview = self.upload([["ana@industria.example", "", "", ""]])

        with mock.patch(
            "api.user_import.invitations.send_institution_invitation",
            side_effect=OSError("SMTP down"),
        ):
            self.confirm(preview)

        self.assertTrue(User.objects.filter(email="ana@industria.example").exists())
        # Nobody is waiting on the page by then: the history is where it shows.
        entry = LogEntry.objects.filter(
            object_id=str(self.institution.pk),
            change_message__startswith="Sent the dashboard invitation",
        ).get()
        self.assertIn(
            "Could not send it to 1: ana@industria.example", entry.change_message
        )

    def test_confirmations_are_serialized(self):
        preview = self.upload([["ana@industria.example", "", "", ""]])

        with CaptureQueriesContext(connection) as queries:
            self.confirm(preview, send_invitations=False)

        self.assertTrue(
            any("pg_advisory_xact_lock" in query["sql"] for query in queries),
            "Two imports confirmed at once must not both create ana@ and Ana@.",
        )

    def test_tampered_preview_is_refused(self):
        response = self.client.post(
            self.import_url,
            {"rows": "not-a-signature", "send_invitations": "on"},
            follow=True,
        )

        self.assertContains(response, "expired or is not valid")
        self.assertEqual(User.objects.filter(is_superuser=False).count(), 0)

    def test_preview_of_another_institution_is_refused(self):
        token = user_import.sign_rows(
            self.other,
            user_import.validate_rows(
                self.other, [{"row": 2, "email": "x@colegio.example", "role": ""}]
            ),
        )

        response = self.client.post(self.import_url, {"rows": token}, follow=True)

        self.assertContains(response, "expired or is not valid")
        self.assertFalse(User.objects.filter(email="x@colegio.example").exists())

    def test_expired_preview_is_refused(self):
        preview = self.upload([["ana@industria.example", "", "", ""]])

        with mock.patch.object(user_import, "PREVIEW_MAX_AGE_SECONDS", -1):
            response = self.confirm(preview)

        self.assertContains(response, "expired or is not valid")
        self.assertFalse(User.objects.filter(email="ana@industria.example").exists())

    def test_signed_rows_cannot_be_edited(self):
        token = user_import.sign_rows(
            self.institution,
            user_import.validate_rows(
                self.institution,
                [{"row": 2, "email": "ana@industria.example", "role": ""}],
            ),
        )
        payload = signing.loads(token, salt=user_import.SIGNING_SALT)
        payload["rows"][0]["role"] = "admin"
        forged = signing.dumps(payload, salt="something-else")

        self.client.post(self.import_url, {"rows": forged})

        self.assertFalse(User.objects.filter(email="ana@industria.example").exists())


class PermissionTests(ImportTestBase):
    def make_operator(self, *codenames):
        operator = User.objects.create_user(
            email="operator@example.com", password=PASSWORD, is_staff=True
        )
        operator.user_permissions.set(
            Permission.objects.filter(
                codename__in=("view_institution", "change_institution", *codenames)
            )
        )
        self.client.force_login(operator)

    def test_operator_without_user_permissions_cannot_import(self):
        self.make_operator()

        self.assertEqual(self.client.get(self.import_url).status_code, 403)
        self.assertEqual(self.client.get(self.template_url).status_code, 403)
        response = self.client.post(
            self.import_url, {"file": xlsx([["ana@industria.example"]])}
        )
        self.assertEqual(response.status_code, 403)
        page = self.client.get(self.change_url)
        self.assertNotContains(page, self.import_url)

    def test_operator_needs_both_permissions(self):
        self.make_operator("add_user")
        self.assertEqual(self.client.get(self.import_url).status_code, 403)

    def test_operator_with_both_permissions_can_import(self):
        self.make_operator("add_user", "add_institutionuser")

        self.assertEqual(self.client.get(self.import_url).status_code, 200)
        self.assertEqual(self.client.get(self.template_url).status_code, 200)

    def test_unknown_institution_is_404(self):
        url = reverse("admin:api_institution_import_users", args=[999999])
        self.assertEqual(self.client.get(url).status_code, 404)


@override_settings(ACCOUNT_EMAILS_IN_BACKGROUND=True)
class BackgroundInvitationTests(ImportTestBase):
    def test_confirm_answers_before_sending(self):
        preview = self.upload(
            [["ana@industria.example", "", "", ""], ["beto@industria.example"]]
        )

        with mock.patch("api.background._executor.submit") as submit:
            response = self.confirm(preview)

        self.assertRedirects(response, self.change_url)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(submit.call_count, 1)
        task, args, kwargs = submit.call_args.args[1:]
        self.assertIs(task, user_import.send_invitations)
        self.assertEqual(args[0], self.institution.pk)
        self.assertEqual(
            sorted(args[1]),
            sorted(
                User.objects.filter(
                    email__in=["ana@industria.example", "beto@industria.example"]
                ).values_list("pk", flat=True)
            ),
        )
        self.assertEqual(kwargs["operator_id"], self.superuser.pk)
        self.assertContains(response, "Sending the invitation to 2 user(s).")
