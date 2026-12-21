"""Read health check for the ``private_data`` connection.

Run after a deploy, or after infra changes the private role's grants:

    python manage.py check_private_data

Exits non-zero when the alias is not configured or cannot read every private
table, so a deploy step can fail on it. A table that is readable but empty is
reported, not failed: a fresh environment can be correct before dbt has
written its first hour.
"""

from django.core.management.base import BaseCommand, CommandError

from private_data.service import PrivateDataUnavailable, check_read, is_configured


class Command(BaseCommand):
    help = "Check that the private_data connection can read respira_private."

    def handle(self, *args, **options):
        if not is_configured():
            raise CommandError(
                "private_data is not configured: set BACKEND_PRIVATE_POSTGRES_USER "
                "and BACKEND_PRIVATE_POSTGRES_PASSWORD."
            )
        try:
            result = check_read()
        except PrivateDataUnavailable as error:
            cause = error.__cause__ or error
            raise CommandError(f"private_data cannot read: {cause}") from error

        self.stdout.write(
            f"user={result['user']} search_path={result['search_path']} "
            f"read_only={'on' if result['read_only'] else 'OFF'}"
        )
        for table, has_rows in result["tables"].items():
            state = "has rows" if has_rows else "empty"
            self.stdout.write(f"  {table}: readable, {state}")
        if not result["read_only"]:
            raise CommandError("private_data transactions are not read-only.")
        self.stdout.write(self.style.SUCCESS("private_data OK"))
