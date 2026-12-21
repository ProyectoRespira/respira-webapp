from collections import Counter

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator
from django.db.models import UniqueConstraint
from django.forms.models import BaseInlineFormSet

from .models import (
    Institution,
    InstitutionAlertRule,
    InstitutionContract,
    InstitutionType,
    MadesPmLimits,
    PanelSection,
    PushBroadcast,
    StationDetails,
    get_institution_contracts,
    ordered_panel_sections,
)
from .station_directory import code_for_station_id, station_options, station_ref


def _option_choices(stations):
    """Select options for station references, with the usual empty choice.

    The empty label doubles as the explanation when an institution has nothing
    under contract, so the operator reads why the list is short rather than
    meeting a blank select.
    """
    options = [(station.id, station.name) for station in stations]
    empty = "---------" if options else "(no sensor under contract)"
    return [("", empty), *options]


def _all_station_choices():
    return _option_choices(station_options())


class StationChoiceField(forms.ChoiceField):
    """A station select whose options are ids and whose value is a ``StationRef``.

    The options carry the registry's numeric id (what links and the admin's
    JavaScript already speak); the cleaned value is the station's
    :class:`~api.station_directory.StationRef`, whose ``station_code`` is
    what the record stores. The id is turned into a code through the
    registry, so a posted id is only ever a way of naming a code the
    directory knows.

    Offers every station in the catalog and in gold by default, public or
    private; a form narrows it by assigning ``choices``.
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("choices", _all_station_choices)
        kwargs.setdefault("label", "Station")
        super().__init__(**kwargs)

    def clean(self, value):
        value = super().clean(value)
        if value in self.empty_values:
            return None
        code = code_for_station_id(value)
        if code is None:
            raise ValidationError(
                self.error_messages["invalid_choice"],
                code="invalid_choice",
                params={"value": value},
            )
        return station_ref(code)


class StationReferenceModelForm(forms.ModelForm):
    """A ModelForm for a model addressed by ``station_code``.

    ``station`` is a :class:`StationChoiceField`; the chosen reference is set
    on the instance in ``clean``, which runs before the model is validated.
    ``station_code`` itself is not a form field (it is ``editable=False``),
    so Django leaves the model's unique constraints on it out of the form's
    validation; ``_post_clean`` checks them, against the instance, and
    reports a clash on the station select.
    """

    station = StationChoiceField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        current = self.instance.station if self.instance.station_code else None
        if current is not None and current.id is not None:
            self.initial.setdefault("station", current.id)

    def clean(self):
        cleaned = super().clean()
        station = cleaned.get("station")
        if station is not None:
            self.instance.station = station
        return cleaned

    def _post_clean(self):
        super()._post_clean()
        if self.errors or not self.instance.station_code:
            return
        for constraint in self.instance._meta.constraints:
            if not (
                isinstance(constraint, UniqueConstraint)
                and "station_code" in constraint.fields
            ):
                continue
            try:
                constraint.validate(type(self.instance), self.instance)
            except ValidationError as error:
                self.add_error("station", error.messages)
        field = self.instance._meta.get_field("station_code")
        if field.unique:
            clash = (
                type(self.instance)
                ._default_manager.filter(station_code=self.instance.station_code)
                .exclude(pk=self.instance.pk)
            )
            if clash.exists():
                self.add_error(
                    "station",
                    f"{self.instance._meta.verbose_name.capitalize()} for this "
                    "station already exist.",
                )


class StationReferenceInlineFormSet(BaseInlineFormSet):
    """Refuses the same station twice in one submission of an inline.

    Each form checks its station against the database, but two new rows in
    the same submission cannot see each other there; without this the
    second would reach the unique constraint as an IntegrityError.
    """

    def clean(self):
        super().clean()
        codes = Counter(
            form.instance.station_code
            for form in self.forms
            if form.has_changed()
            and not self._should_delete_form(form)
            and form.instance.station_code
        )
        if any(count > 1 for count in codes.values()):
            raise ValidationError("The same sensor is listed more than once.")


class InstitutionContractForm(StationReferenceModelForm):
    class Meta:
        model = InstitutionContract
        fields = "__all__"


class StationDetailsForm(StationReferenceModelForm):
    class Meta:
        model = StationDetails
        fields = "__all__"


def panel_sections_field(**kwargs):
    """Checkboxes over the panel's pages, in the order the panel shows them."""
    return forms.MultipleChoiceField(
        choices=PanelSection.choices,
        widget=forms.CheckboxSelectMultiple,
        **kwargs,
    )


class InstitutionTypeForm(forms.ModelForm):
    """Edits a type's default sections as checkboxes instead of raw JSON."""

    sections = panel_sections_field(
        help_text="Panel pages institutions of this type see, unless one has its own.",
    )

    class Meta:
        model = InstitutionType
        fields = ("name", "code", "sections")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk is None:
            # A new type starts with every page, as every panel had before
            # sections could be chosen; unticking is the deliberate step.
            self.initial.setdefault("sections", list(PanelSection.values))

    def clean_sections(self):
        return ordered_panel_sections(self.cleaned_data["sections"])


class InstitutionForm(forms.ModelForm):
    """The institution's own panel sections, or none to follow its type.

    ``Institution.sections`` is ``None`` while the institution follows its
    type, so the form adds a switch for that rather than reading the intent off
    the checkboxes: comparing them with the type's list would mistake a change
    of type, with the boxes left as they were, for a deliberate custom list.

    The boxes always show what the panel shows today, the type's sections
    included, so the starting point of a custom list is the current one. With
    the switch off they are ignored; ticking them without the switch is
    reported rather than dropped on save, since that change would otherwise
    vanish without a word.
    """

    customize_sections = forms.BooleanField(
        required=False,
        label="Custom sections",
        help_text=(
            "Off: the institution sees the sections of its type. "
            "On: it sees only the ones ticked below."
        ),
    )
    sections = panel_sections_field(required=False, label="Sections")

    class Meta:
        model = Institution
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["customize_sections"] = self.instance.sections is not None
        self.initial["sections"] = self.instance.panel_sections()

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("customize_sections"):
            if not cleaned.get("sections"):
                self.add_error(
                    "sections",
                    "Choose at least one section, or turn off custom sections.",
                )
            else:
                cleaned["sections"] = ordered_panel_sections(cleaned["sections"])
        else:
            if "sections" in self.changed_data:
                self.add_error(
                    "customize_sections",
                    "The sections were changed: turn this on to keep them for "
                    "this institution, or undo the change to follow its type.",
                )
            cleaned["sections"] = None
        return cleaned


# What the operator reads under each MADES limit field. It supersedes the
# model's own help_text, which still carries the wording of migration 0032
# ("A confirmar"): changing that would add a migration for a string nobody sees
# outside this form.
MADES_LIMIT_HELP = (
    "µg/m³, per MADES Resolución 259/2015. Leave blank only when the "
    'resolution sets no limit for it: the panel then shows "Sin límite MADES" '
    "instead of a number."
)


class MadesPmLimitsForm(forms.ModelForm):
    """The four limits, with help text saying what a blank one means (#347)."""

    class Meta:
        model = MadesPmLimits
        fields = ("pm25_h24", "pm25_annual", "pm10_h24", "pm10_annual")
        help_texts = {name: MADES_LIMIT_HELP for name in fields}


class InstitutionAlertRuleForm(StationReferenceModelForm):
    """Offers only the sensors that belong to the chosen institution.

    A picker listing every station on the platform offers a handful of right
    answers and many wrong ones, and each wrong one configures an institution's
    wording onto somebody else's sensor — visible only when the wrong followers
    receive it.

    The narrowing happens in two places, because they cover different moments:

    * ``__init__`` narrows the queryset to whatever institution the form
      already knows about — the one being edited, or the one just posted. This
      is what the browser renders, and what a posted value is validated
      against, so a station outside it is rejected by the field itself.
    * ``clean`` fills the field in when it was left blank *and the institution
      leases exactly one sensor*, since there is then only one valid choice and
      making the operator select it adds nothing. With several under contract
      there is no such answer to infer, so a blank is reported instead of one
      being guessed — silently picking a sensor would attach the rule to a
      sensor nobody chose.

    A JavaScript companion (``institution_alert_rule.js``) repopulates the
    select as soon as the institution changes, so the narrowing is visible
    before saving rather than only enforced on submit. It is a convenience:
    with scripting off, the server-side rules above still hold.
    """

    class Meta:
        model = InstitutionAlertRule
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        institution = self._known_institution()
        # No institution chosen yet: an empty list says "pick one first"
        # rather than inviting a choice that would have to be rejected.
        stations = institution_stations(institution) if institution else []
        self.fields["station"].choices = _option_choices(stations)
        self.fields["station"].required = False
        self.fields[
            "station"
        ].help_text = "A sensor under contract to the selected institution."

    def _known_institution(self):
        """The institution this form is about, from the POST or the instance.

        Reads the raw posted value rather than ``cleaned_data``: ``__init__``
        runs before validation, and the choices it sets are what that
        validation then checks the posted station against.
        """
        if self.data:
            raw = self.data.get(self.add_prefix("institution"))
            if raw:
                return Institution.objects.filter(pk=raw).first()
        return getattr(self.instance, "institution", None)

    def clean(self):
        cleaned = super().clean()
        institution = cleaned.get("institution")
        if institution is None:
            # Already reported as a required-field error; a second message
            # about the station it would have resolved is just noise.
            return cleaned

        stations = institution_stations(institution)
        if not stations:
            raise forms.ValidationError(
                {
                    "institution": (
                        "This institution has no sensor under contract, so "
                        "there is nothing to alert about. Add an institution "
                        "contract first."
                    )
                }
            )

        if cleaned.get("station") is None:
            if len(stations) > 1:
                # Nothing to infer: naming one of several on the operator's
                # behalf would attach the rule to a sensor they never chose.
                raise forms.ValidationError(
                    {
                        "station": (
                            "This institution has several sensors under "
                            "contract. Choose which one this alert is about."
                        )
                    }
                )
            # Blank is the ordinary case with scripting off, and with one
            # sensor under contract it is the only valid answer anyway.
            cleaned["station"] = stations[0]
            self.instance.station = stations[0]
        return cleaned


def institution_stations(institution):
    """The stations one institution may be notified about, by name.

    Read from *this* institution's contracts, by code, so a shared sensor
    reaches this institution's audience only, never the co-tenant's. Cannot
    repeat a station: ``(institution, station_code)`` is unique. A list of
    :class:`~api.station_directory.StationRef`, private stations included.

    Every contract, valid today or not: this feeds the admin's own pickers,
    where an operator prepares a rule or a broadcast ahead of a contract's
    start. What an institution *reads* goes through the valid ones only.
    """
    return [
        contract.station
        for contract in get_institution_contracts(institution, valid_only=False)
        if contract.station is not None
    ]


class PushBroadcastForm(forms.Form):
    """The manual notification an operator composes on the confirmation page.

    A plain ``Form``, not a ``ModelForm``: the ``PushBroadcast`` row is the
    record that a send was *attempted*, so it is created at send time rather
    than existing as an editable draft that could be submitted twice.

    ``scope`` decides which of ``institution`` / ``station`` is required, and
    the two are enforced independently of how they are shown: a JavaScript
    companion hides the field a scope has no use for, and ``clean`` rejects a
    missing one regardless. Hiding alone would be no constraint at all — with
    scripting off every field is visible — and validating alone would leave an
    operator picking a sensor for a send that ignores it.

    The station picker narrows to the chosen institution's own sensors, for the
    same reason ``InstitutionAlertRuleForm`` does: a list of every station on
    the platform offers one right answer and many wrong ones, and each wrong
    one sends an institution's announcement to somebody else's followers —
    a push that cannot be recalled, and is visible only to the people who
    should never have received it.

    Narrowing only applies once an institution is chosen. With none, the field
    keeps every station, because a station-scoped send is also how an outage on
    a public sensor under no contract at all — FIUNA, AireLibre, MADES — is
    announced to the people following it.

    Unlike ``InstitutionAlertRuleForm``, the narrowing here is *not* imposed on
    the field's queryset for validation, only for what the select renders. The
    scope decides whether the pairing matters at all — ``ALL`` deliberately
    discards a leftover institution *and* station — and a field-level queryset
    would reject the pair before ``clean`` ever learns the scope. So the
    boundary is enforced in ``clean``, which also lets the refusal name the
    mismatch instead of emitting "not one of the available choices".
    """

    scope = forms.ChoiceField(
        choices=PushBroadcast.SCOPE_CHOICES,
        label="Recipients",
        help_text="Who receives this notification.",
    )
    institution = forms.ModelChoiceField(
        queryset=Institution.objects.order_by("legal_name"),
        required=False,
        help_text=(
            "Whose followers to notify. Choosing one also narrows the sensor "
            "list below to that institution's own sensors."
        ),
    )
    station = StationChoiceField(
        required=False,
        label="Sensor",
        help_text="The sensor whose followers to notify.",
    )
    push_title = forms.CharField(
        max_length=100,
        label="Title",
        help_text="Shown in bold on the device.",
    )
    push_body = forms.CharField(
        max_length=500,
        label="Message",
        widget=forms.Textarea(attrs={"rows": 4, "cols": 60}),
        help_text="The notification body. Plain text — no {station} substitution here.",
    )

    class Media:
        # Repopulates the station select when the institution changes, so the
        # narrowing is visible while composing rather than only enforced on
        # submit. Progressive enhancement: the rules below hold without it.
        js = ("admin/js/push_broadcast_compose.js",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        institution = self._posted_institution()
        if institution is not None:
            # Only what the widget renders, so a redisplay after a validation
            # error shows the narrowed list the operator should have seen. The
            # field still accepts any station; `clean` is what judges the pair,
            # because only it knows the scope.
            self.fields["station"].widget.choices = _option_choices(
                institution_stations(institution)
            )

    def _posted_institution(self):
        """The institution this submission is about, read from the raw POST.

        ``__init__`` runs before validation, so ``cleaned_data`` does not exist
        yet. A GET has no data at all and leaves the full list, which is what
        the composer opens with.
        """
        if not self.data:
            return None
        raw = self.data.get(self.add_prefix("institution"))
        if not raw:
            return None
        return Institution.objects.filter(pk=raw).first()

    def clean(self):
        cleaned = super().clean()
        scope = cleaned.get("scope")

        if scope == PushBroadcast.SCOPE_STATION and not cleaned.get("station"):
            raise forms.ValidationError(
                {"station": "Choose the sensor whose followers should be notified."}
            )
        if scope == PushBroadcast.SCOPE_INSTITUTION and not cleaned.get("institution"):
            raise forms.ValidationError(
                {"institution": "Choose the institution whose followers to notify."}
            )
        if scope == PushBroadcast.SCOPE_ALL:
            # Cleared rather than rejected: a selection left over from switching
            # scope must not quietly narrow a send meant for every user. This is
            # also what "All users needs no institution or sensor" amounts to in
            # practice — a leftover pair is discarded, never demanded.
            cleaned["institution"] = None
            cleaned["station"] = None
            return cleaned

        if scope == PushBroadcast.SCOPE_INSTITUTION:
            # Same reasoning, one field along: this scope derives its audience
            # from the institution's contracts, so a sensor left selected from
            # before the scope changed had no part in choosing the recipients.
            # Storing it anyway would leave the log naming a sensor that did
            # not determine who was notified — and the companion script hides
            # this field here, so the browser posts a value the operator can no
            # longer see.
            cleaned["station"] = None
            return cleaned

        self._reject_foreign_station(cleaned)
        return cleaned

    def _reject_foreign_station(self, cleaned):
        """Refuses a station that belongs to somebody other than the institution.

        This is the actual enforcement, not a second line of defence: the
        narrowing in ``__init__`` only shapes the select, so a posted pair — a
        hand-edited POST, a stale page, scripting off — is judged here. Running
        after the ``ALL`` branch has returned is what lets that scope keep
        discarding a leftover pair instead of erroring on it.

        An institution with no station under contract is caught by the same
        check: a station-scoped send for it can only name somebody else's
        sensor.
        """
        institution = cleaned.get("institution")
        station = cleaned.get("station")
        if institution is None or station is None:
            return

        codes = {own.station_code for own in institution_stations(institution)}
        if station.station_code not in codes:
            self.add_error(
                "station",
                f"{station.name} does not belong to {institution}. An "
                "institution's notification can only go to its own sensors.",
            )


class StationStatusOverrideForm(forms.Form):
    """Reason captured on the activate/deactivate confirmation page.

    The note is what tells the next operator *why* a station was turned off, so
    it is required here even though ``StationOverride.note`` stays optional at
    the model level — an override can also be created by hand for other fields.
    """

    note = forms.CharField(
        label="Reason",
        widget=forms.Textarea(attrs={"rows": 4, "cols": 60}),
        help_text="Why this station is being activated or deactivated.",
        strip=True,
    )


class UserImportUploadForm(forms.Form):
    """Step one of the bulk import: the filled-in template."""

    file = forms.FileField(
        label="Excel file",
        validators=[FileExtensionValidator(["xlsx"])],
        help_text="The users template, filled in: one row per person.",
        widget=forms.ClearableFileInput(attrs={"accept": ".xlsx"}),
    )


class UserImportConfirmForm(forms.Form):
    """Step two: create what the preview showed."""

    rows = forms.CharField(widget=forms.HiddenInput)
    send_invitations = forms.BooleanField(
        label="Email each new user the invitation to create their password",
        required=False,
        initial=True,
    )
