"""Keeps private models on the ``private_data`` connection and off ``default``.

Routing is by app: every model of the ``private_data`` app reads (and would
write, if its own guard let it) through ``private_data``, and nothing the
router decides ever sends another app's model there. An explicit
``.using("private_data")`` on a shared model (``api.Stations`` and the other
tables respira_private mirrors from gold) is still honoured, since that is how
those tables are meant to be read from the private schema.
"""

PRIVATE_DATA_DB = "private_data"
PRIVATE_DATA_APP = "private_data"


def is_private_model(model_or_instance) -> bool:
    # Reads `_meta` off whatever it is given rather than off `type(...)`:
    # allow_relation receives instances, some of them lazy proxies
    # (`request.user` is a SimpleLazyObject), and only attribute access
    # reaches through those.
    return model_or_instance._meta.app_label == PRIVATE_DATA_APP


class PrivateDataRouter:
    def db_for_read(self, model, **hints):
        return PRIVATE_DATA_DB if is_private_model(model) else None

    def db_for_write(self, model, **hints):
        # Writes are refused before they get here (ReadOnlyGoldModel), and the
        # connection itself is read-only. Routing them to private_data anyway
        # means that if both ever gave way, the write would still not land on
        # `default`.
        return PRIVATE_DATA_DB if is_private_model(model) else None

    def allow_relation(self, obj1, obj2, **hints):
        # Rows on different connections cannot be joined; a relation between
        # a private row and a default one would query the wrong database.
        if is_private_model(obj1) != is_private_model(obj2):
            return False
        return None

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        # Django never migrates anything onto private_data, and never touches
        # the private tables from default: respira-data owns their DDL.
        if db == PRIVATE_DATA_DB or app_label == PRIVATE_DATA_APP:
            return False
        return None
