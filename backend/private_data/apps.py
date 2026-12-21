from django.apps import AppConfig


class PrivateDataConfig(AppConfig):
    """Read-only access to respira_private, the institutional serving schema.

    respira-data's dbt project `respira_private` builds the tables; this app
    only maps them. It has no migrations module on purpose: Django must never
    create, alter or drop a table it does not own, and the models here are
    unmanaged besides. Every model in it is routed to the `private_data`
    connection by ``routers.PrivateDataRouter``.
    """

    default_auto_field = "django.db.models.BigAutoField"
    name = "private_data"
    verbose_name = "Institutional private data (read-only)"
