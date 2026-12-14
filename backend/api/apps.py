from django.apps import AppConfig


class ApiConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "api"

    def ready(self):
        # Connects the WEB 07 receiver that removes a station's public
        # followers when a publication change hides it.
        from . import public_followers  # noqa: F401
