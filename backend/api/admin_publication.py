"""Admin for station publication: who may see which station.

Reads the ``respira_control`` relations (``api/control.py``) and writes the
two policy tables, always through ``api.publication`` so every change carries
its audit row in the same transaction.

Anyone with the view permission can consult the catalog, the policies and
their history; only superusers can change them. That rule is checked here,
on ``is_superuser``, rather than through model permissions: the Superadmin
role group holds every model permission, and publishing a station is a
decision this backlog reserves for superusers specifically.

Changes are never made through Django's add/change forms. Each one goes
through a preview the operator confirms, with a reason, and a date to publish
from when publishing:

* on the station list, bulk actions publish, make private, or remove the
  station's explicit policy so it follows its sources again;
* on the source policy list, "Set a source policy" changes one source, and
  its preview says how many stations it reaches and which of them change.

There is no CSV import, by design.
"""

from django import forms
from django.contrib import admin, messages
from django.contrib.admin import helpers
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import OuterRef, Q, Subquery
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join

from accounts.admin_base import ReadOnlyModelAdmin

from .control import (
    EffectiveStationPolicy,
    SourcePublicationPolicy,
    StationCatalog,
    StationPublicationPolicy,
    StationPublicationPolicyAudit,
)
from .publication import (
    PRIVATE_BY_DEFAULT,
    SCOPE_SOURCE,
    SCOPE_STATION,
    EffectiveState,
    PolicyChange,
    apply_policy_changes,
    effective_states,
    known_source_codes,
    preview_policy_changes,
    stations_fed_by,
)

PREVIEW_TEMPLATE = "admin/api/publication/change_preview.html"

# Shown on every confirmation: the backend hides a station from the public API
# at once, but gold keeps its rows until the pipeline's next enforced run.
PIPELINE_NOTICE = (
    "The public API applies the change immediately. Gold itself is reconciled "
    "on the pipeline's next scheduled run."
)

DATETIME_INPUT_FORMATS = ["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"]

STEP_PREVIEW = "preview"
STEP_APPLY = "apply"


def is_publication_admin(user) -> bool:
    """Whether ``user`` may change publication policies: active superusers only."""
    return bool(user and user.is_active and user.is_superuser)


def _actor(request) -> str:
    # The audit names people by email, with no foreign key: it has to outlive
    # the account. USERNAME_FIELD is the email (accounts.User).
    return request.user.get_username()


class PublicationChangeForm(forms.Form):
    """The part of every publication change the operator types.

    ``digest`` ties a confirmation to the preview it was given for; ``confirm``
    is required only on the final step, so the preview itself can be reached
    without it.
    """

    reason = forms.CharField(
        label="Reason",
        strip=True,
        widget=forms.Textarea(attrs={"rows": 3, "cols": 60}),
        help_text="Why this change is being made. Stored in the policy history.",
    )
    publish_from = forms.DateTimeField(
        label="Publish data from (UTC)",
        required=False,
        input_formats=DATETIME_INPUT_FORMATS,
        widget=forms.DateTimeInput(
            attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"
        ),
        help_text=(
            "Required when publishing. Readings before this instant stay "
            "private; a future date keeps the station hidden until then."
        ),
    )
    confirm = forms.BooleanField(
        label="I have reviewed the preview and confirm this change",
        required=False,
    )
    digest = forms.CharField(widget=forms.HiddenInput, required=False)

    def __init__(self, *args, publishing=False, **kwargs):
        # `publishing` is fixed by the station actions; the source form reads
        # it from its own `visibility` field in `clean`.
        self.publishing = publishing
        super().__init__(*args, **kwargs)

    def clean(self):
        cleaned = super().clean()
        if self.publishing and not cleaned.get("publish_from"):
            self.add_error(
                "publish_from", "Publishing requires the date data is published from."
            )
        return cleaned


class SourcePolicyForm(PublicationChangeForm):
    VISIBILITY_CHOICES = [("public", "Public"), ("private", "Private")]

    source_code = forms.ChoiceField(label="Source")
    visibility = forms.ChoiceField(
        label="Visibility", choices=VISIBILITY_CHOICES, widget=forms.RadioSelect
    )

    field_order = ["source_code", "visibility", "publish_from", "reason", "confirm"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        policies = {p.source_code: p for p in SourcePublicationPolicy.objects.all()}
        choices = []
        for code in known_source_codes():
            policy = policies.get(code)
            if policy is None:
                state = "no policy: private"
            else:
                state = "public" if policy.is_public else "private"
            choices.append((code, f"{code} ({state})"))
        self.fields["source_code"].choices = choices

    def clean(self):
        self.publishing = self.cleaned_data.get("visibility") == "public"
        return super().clean()


def _state_from_annotations(obj) -> EffectiveState:
    if obj.effective_is_public is None:
        return PRIVATE_BY_DEFAULT
    return EffectiveState(
        is_public=obj.effective_is_public,
        publish_from=obj.effective_publish_from,
        decision_source=obj.effective_decision_source,
    )


class _PublicationFlowMixin:
    """The preview-then-confirm flow shared by station actions and source changes."""

    def _run_flow(self, request, form, build_changes, *, context):
        """Validate, preview and apply. Returns the result, or None to re-render.

        On the preview step and on any problem the caller renders
        ``PREVIEW_TEMPLATE`` with ``context`` (which this fills in); on a
        confirmed, still-current apply it returns the applied result.
        """
        step = request.POST.get("step")
        context["preview"] = None
        if step not in (STEP_PREVIEW, STEP_APPLY) or not form.is_valid():
            return None

        changes = build_changes(form.cleaned_data)
        reason = form.cleaned_data["reason"]
        try:
            preview = preview_policy_changes(
                changes, actor=_actor(request), reason=reason
            )
        except ValidationError as error:
            form.add_error(None, error)
            return None
        context["preview"] = preview
        context["digest"] = preview.digest()

        if step != STEP_APPLY:
            return None
        if form.cleaned_data.get("digest") != preview.digest():
            context["stale_preview"] = True
            return None
        if not form.cleaned_data.get("confirm"):
            form.add_error("confirm", "Confirm the change to apply it.")
            return None
        try:
            return apply_policy_changes(changes, actor=_actor(request), reason=reason)
        except ValidationError as error:
            form.add_error(None, error)
            return None

    def _render(self, request, form, context):
        context.update(
            {
                **self.admin_site.each_context(request),
                "opts": self.opts,
                "form": form,
                "media": self.media + form.media,
                "pipeline_notice": PIPELINE_NOTICE,
                "now": timezone.now(),
            }
        )
        return TemplateResponse(request, PREVIEW_TEMPLATE, context)

    def _report(self, request, result):
        changed = len(result.changed_impacts)
        written = len(result.changes) - len(result.unchanged_policies)
        self.message_user(
            request,
            f"{written} polic{'y' if written == 1 else 'ies'} recorded; "
            f"{changed} station(s) changed visibility.",
            messages.SUCCESS,
        )
        if result.unchanged_policies:
            self.message_user(
                request,
                "Already set, left unchanged: "
                + ", ".join(result.unchanged_policies)
                + ".",
                messages.INFO,
            )
        self.message_user(request, PIPELINE_NOTICE, messages.INFO)


class VisibilityFilter(admin.SimpleListFilter):
    title = "visibility"
    parameter_name = "visibility"

    def lookups(self, request, model_admin):
        return (
            ("public", "Public"),
            ("scheduled", "Scheduled"),
            ("private", "Private"),
        )

    def queryset(self, request, queryset):
        now = timezone.now()
        if self.value() == "public":
            return queryset.filter(
                effective_is_public=True, effective_publish_from__lte=now
            )
        if self.value() == "scheduled":
            return queryset.filter(
                effective_is_public=True, effective_publish_from__gt=now
            )
        if self.value() == "private":
            # No row in the view reads as private too: absence never publishes.
            return queryset.filter(
                Q(effective_is_public=False) | Q(effective_is_public__isnull=True)
            )
        return queryset


class DecisionSourceFilter(admin.SimpleListFilter):
    title = "decided by"
    parameter_name = "decided_by"

    def lookups(self, request, model_admin):
        return EffectiveStationPolicy.DecisionSource.choices

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(effective_decision_source=self.value())
        return queryset


class SourceFilter(admin.SimpleListFilter):
    title = "source"
    parameter_name = "source"

    def lookups(self, request, model_admin):
        return [(code, code) for code in known_source_codes()]

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(source_codes__contains=[self.value()])
        return queryset


@admin.register(StationCatalog)
class StationPublicationAdmin(_PublicationFlowMixin, ReadOnlyModelAdmin):
    """The station catalog with each station's effective publication decision.

    The catalog is the pipeline's, so nothing here edits it; the actions write
    station policies. A station whose sources are not all covered by a policy
    shows as private, decided by default: absence of a policy never publishes.
    """

    list_display = (
        "name",
        "station_code",
        "station_id",
        "sources",
        "region_code",
        "is_active",
        "visibility",
        "publish_from",
        "decided_by",
    )
    list_filter = (
        VisibilityFilter,
        DecisionSourceFilter,
        SourceFilter,
        "is_active",
    )
    search_fields = ("name", "station_code")
    ordering = ("name",)
    readonly_fields = (
        "name",
        "station_code",
        "station_id",
        "sources",
        "region_code",
        "is_active",
        "refreshed_at",
        "visibility",
        "publish_from",
        "decided_by",
        "explicit_policy",
        "policy_history",
    )
    fieldsets = (
        (None, {"fields": ("name", "station_code", "station_id")}),
        (
            "Pipeline",
            {"fields": ("sources", "region_code", "is_active", "refreshed_at")},
        ),
        (
            "Publication",
            {
                "fields": (
                    "visibility",
                    "publish_from",
                    "decided_by",
                    "explicit_policy",
                    "policy_history",
                )
            },
        ),
    )
    actions = ("publish_stations", "make_stations_private", "remove_station_policies")

    def get_queryset(self, request):
        effective = EffectiveStationPolicy.objects.filter(
            station_code=OuterRef("station_code")
        )
        return (
            super()
            .get_queryset(request)
            .annotate(
                effective_is_public=Subquery(effective.values("is_public")[:1]),
                effective_publish_from=Subquery(effective.values("publish_from")[:1]),
                effective_decision_source=Subquery(
                    effective.values("decision_source")[:1]
                ),
            )
        )

    @admin.display(description="Sources")
    def sources(self, obj):
        return ", ".join(obj.source_codes)

    @admin.display(description="Visibility")
    def visibility(self, obj):
        return _state_from_annotations(obj).label()

    @admin.display(description="Publish from", ordering="effective_publish_from")
    def publish_from(self, obj):
        return _state_from_annotations(obj).publish_from

    @admin.display(description="Decided by")
    def decided_by(self, obj):
        source = _state_from_annotations(obj).decision_source
        return EffectiveStationPolicy.DecisionSource(source).label

    @admin.display(description="Explicit station policy")
    def explicit_policy(self, obj):
        policy = StationPublicationPolicy.objects.filter(pk=obj.station_code).first()
        if policy is None:
            return "None: the station follows its sources."
        state = "Public" if policy.is_public else "Private"
        if policy.is_public:
            state += f" from {policy.publish_from:%Y-%m-%d %H:%M} UTC"
        return f"{state}. Set by {policy.updated_by}: {policy.reason}"

    @admin.display(description="Policy history")
    def policy_history(self, obj):
        rows = StationPublicationPolicyAudit.objects.filter(
            scope=SCOPE_STATION, target_code=obj.station_code
        )[:20]
        if not rows:
            return "No station policy changes recorded."
        return format_html(
            "<ul>{}</ul>",
            format_html_join(
                "",
                "<li>{} — {}: {} → {} ({})</li>",
                (
                    (
                        f"{row.changed_at:%Y-%m-%d %H:%M} UTC",
                        row.actor,
                        _audit_state(row.previous_is_public),
                        _audit_state(row.new_is_public, removed=True),
                        row.reason,
                    )
                    for row in rows
                ),
            ),
        )

    def has_publication_permission(self, request):
        return is_publication_admin(request.user)

    @admin.action(description="Publish selected stations", permissions=["publication"])
    def publish_stations(self, request, queryset):
        return self._station_change(
            request, queryset, is_public=True, action="publish_stations"
        )

    @admin.action(
        description="Make selected stations private", permissions=["publication"]
    )
    def make_stations_private(self, request, queryset):
        return self._station_change(
            request, queryset, is_public=False, action="make_stations_private"
        )

    @admin.action(
        description="Remove explicit policy (follow sources)",
        permissions=["publication"],
    )
    def remove_station_policies(self, request, queryset):
        return self._station_change(
            request, queryset, is_public=None, action="remove_station_policies"
        )

    def _station_change(self, request, queryset, *, is_public, action):
        if not is_publication_admin(request.user):
            raise PermissionDenied
        stations = list(queryset.order_by("name", "station_code"))
        bound = request.POST.get("step") in (STEP_PREVIEW, STEP_APPLY)
        form = PublicationChangeForm(
            request.POST if bound else None, publishing=is_public is True
        )
        if is_public is not True:
            # Only publishing takes a date; offering it elsewhere would invite
            # a value that is then silently dropped.
            del form.fields["publish_from"]

        def build_changes(cleaned):
            return [
                PolicyChange(
                    scope=SCOPE_STATION,
                    target_code=station.station_code,
                    is_public=is_public,
                    publish_from=cleaned.get("publish_from"),
                )
                for station in stations
            ]

        titles = {
            True: "Publish stations",
            False: "Make stations private",
            None: "Remove explicit station policies",
        }
        context = {"title": titles[is_public]}
        result = self._run_flow(request, form, build_changes, context=context)
        if result is not None:
            self._report(request, result)
            return None

        current = effective_states(station.station_code for station in stations)
        context.update(
            {
                "selection": [
                    (station, current.get(station.station_code, PRIVATE_BY_DEFAULT))
                    for station in stations
                ],
                "action": action,
                "action_checkbox_name": helpers.ACTION_CHECKBOX_NAME,
                "cancel_url": reverse("admin:api_stationcatalog_changelist"),
            }
        )
        return self._render(request, form, context)


def _audit_state(is_public, removed=False):
    if is_public is None:
        return "removed" if removed else "none"
    return "public" if is_public else "private"


@admin.register(SourcePublicationPolicy)
class SourcePublicationPolicyAdmin(_PublicationFlowMixin, ReadOnlyModelAdmin):
    """Source policies, and the one place they are changed.

    A source without a row is private; the changelist names the sources in
    that state so their absence is visible rather than implied.
    """

    list_display = (
        "source_code",
        "visibility",
        "publish_from",
        "station_count",
        "reason",
        "updated_by",
        "updated_at",
    )
    search_fields = ("source_code", "reason", "updated_by")
    ordering = ("source_code",)
    change_list_template = "admin/api/sourcepublicationpolicy/change_list.html"

    def get_urls(self):
        return [
            path(
                "set/",
                self.admin_site.admin_view(self.set_policy_view),
                name="api_sourcepublicationpolicy_set",
            ),
            *super().get_urls(),
        ]

    @admin.display(description="Visibility")
    def visibility(self, obj):
        return EffectiveState(
            is_public=obj.is_public,
            publish_from=obj.publish_from,
            decision_source=EffectiveStationPolicy.DecisionSource.SOURCE,
        ).label()

    @admin.display(description="Stations")
    def station_count(self, obj):
        return stations_fed_by(obj.source_code).count()

    def changelist_view(self, request, extra_context=None):
        with_policy = set(
            SourcePublicationPolicy.objects.values_list("source_code", flat=True)
        )
        extra_context = {
            **(extra_context or {}),
            "can_set_policy": is_publication_admin(request.user),
            "sources_without_policy": [
                (code, stations_fed_by(code).count())
                for code in known_source_codes()
                if code not in with_policy
            ],
        }
        return super().changelist_view(request, extra_context=extra_context)

    def set_policy_view(self, request):
        if not is_publication_admin(request.user):
            raise PermissionDenied
        bound = request.method == "POST"
        form = SourcePolicyForm(
            request.POST if bound else None,
            initial={"source_code": request.GET.get("source")},
        )

        def build_changes(cleaned):
            is_public = cleaned["visibility"] == "public"
            return [
                PolicyChange(
                    scope=SCOPE_SOURCE,
                    target_code=cleaned["source_code"],
                    is_public=is_public,
                    publish_from=cleaned.get("publish_from") if is_public else None,
                )
            ]

        context = {
            "title": "Set a source policy",
            "is_source_change": True,
            "cancel_url": reverse("admin:api_sourcepublicationpolicy_changelist"),
        }
        result = self._run_flow(request, form, build_changes, context=context)
        if result is not None:
            self._report(request, result)
            return redirect("admin:api_sourcepublicationpolicy_changelist")
        return self._render(request, form, context)


@admin.register(StationPublicationPolicy)
class StationPublicationPolicyAdmin(ReadOnlyModelAdmin):
    """Explicit station policies, read-only: they are set from the station list."""

    list_display = (
        "station_code",
        "station_name",
        "is_public",
        "publish_from",
        "reason",
        "updated_by",
        "updated_at",
    )
    list_filter = ("is_public",)
    search_fields = ("station_code", "reason", "updated_by")
    ordering = ("station_code",)

    @admin.display(description="Station")
    def station_name(self, obj):
        catalog = StationCatalog.objects.filter(pk=obj.station_code).first()
        # A private policy may exist for a code the catalog does not list yet.
        return catalog.name if catalog else "Not in the catalog"


@admin.register(StationPublicationPolicyAudit)
class StationPublicationPolicyAuditAdmin(ReadOnlyModelAdmin):
    """The append-only history of every policy change; nobody can edit it."""

    list_display = (
        "changed_at",
        "scope",
        "target_code",
        "previous_state",
        "new_state",
        "actor",
        "reason",
    )
    list_filter = ("scope", "new_is_public")
    search_fields = ("target_code", "actor", "reason")
    ordering = ("-changed_at", "-id")

    @admin.display(description="Before")
    def previous_state(self, obj):
        state = _audit_state(obj.previous_is_public)
        if obj.previous_is_public:
            state += f" from {obj.previous_publish_from:%Y-%m-%d %H:%M} UTC"
        return state

    @admin.display(description="After")
    def new_state(self, obj):
        state = _audit_state(obj.new_is_public, removed=True)
        if obj.new_is_public:
            state += f" from {obj.new_publish_from:%Y-%m-%d %H:%M} UTC"
        return state
