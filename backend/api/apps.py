from django.apps import AppConfig


class ApiConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "api"

    def ready(self) -> None:
        # Connects the receivers that revoke mobile app tokens when an account
        # is deactivated, changes password or leaves its institution.
        from . import mobile_auth  # noqa: F401
