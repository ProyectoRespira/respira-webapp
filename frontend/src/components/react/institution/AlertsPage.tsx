import {
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
  type FormEvent,
} from "react";

import {
  ALERT_BODY_MAX_LENGTH,
  ALERT_THRESHOLD_MAX,
  ALERT_THRESHOLD_MIN,
  ALERT_TITLE_MAX_LENGTH,
  type InstitutionAlertConfig,
  type InstitutionAlertRule,
  type InstitutionKind,
  type InstitutionRole,
} from "../../../data/institution";
import type { Lang } from "../../../i18n/config";
import {
  format,
  useInstitutionCopy,
  type InstitutionCopyKey,
} from "../../../i18n/institution";
import {
  InstitutionApiError,
  createAlertRule,
  fetchAlertRules,
  setAlertRuleActive,
} from "../../../store/institution";
import { formatShortDate, formatTime } from "../../../utils/institution-format";
import { AQI_SCALE, aqiBand } from "../../../utils/institution-readings";
import { INSTITUTION_LOGIN_PATH } from "../../../utils/institution-session";
import { NotificationsPanel } from "./NotificationsPanel";
import {
  Dot,
  Kicker,
  PanelButton,
  PanelCard,
  PanelNotice,
  PanelTitle,
} from "./panel-ui";
import { Skeleton } from "./ui";

/**
 * The seeded sensitive groups (api migration 0012), by key. The API's `label`
 * is Spanish whatever the panel's language, so it is only the fallback for a
 * group added later that has no copy here yet.
 */
const GROUP_COPY: Record<string, InstitutionCopyKey> = {
  elderly: "groupElderly",
  heart_disease: "groupHeartDisease",
  lung_disease: "groupLungDisease",
  infants: "groupInfants",
  children: "groupChildren",
  diabetes: "groupDiabetes",
};

type Copy = ReturnType<typeof useInstitutionCopy>;

// Loaded in the browser, like the action log: the list changes as an admin
// adds to it or pauses a rule, so it owns its state from the start.
type RulesState =
  | { status: "loading" }
  | { status: "ready"; items: InstitutionAlertRule[] }
  | { status: "error" }
  | { status: "expired" }
  /** #336 is not deployed — `/alert-rules/` answers 404. */
  | { status: "unavailable" };

const byThreshold = (a: InstitutionAlertRule, b: InstitutionAlertRule) =>
  a.threshold - b.threshold || a.id - b.id;

/**
 * A 403 on a write that is not a CSRF failure: the caller is not (or no longer)
 * an admin. DRF answers a CSRF failure with 403 too, and telling someone they
 * lack the role when their token went stale would send them to the wrong fix.
 */
const isRoleRefusal = (error: unknown): boolean =>
  error instanceof InstitutionApiError &&
  error.code === "forbidden" &&
  !/csrf/i.test(error.message);

/** The level a rule starts alerting at: it fires strictly above its threshold. */
const firingBand = (threshold: number): number | null => aqiBand(threshold + 1);

const levelName = (copy: Copy, band: number | null): string | null =>
  band == null ? null : copy[`aqiLevel${band}` as InstitutionCopyKey];

/**
 * Alertas (#339): the sensor's alert rules, and what has been sent.
 *
 * Every institution user sees the rules with their state, what they say and
 * how many devices they reach. Only an admin gets "Nueva regla" and the
 * pause/resume action (#314); a member reads the list with a line saying why
 * there is nothing to press. The backend enforces the same rule — hiding the
 * controls only spares a member a button that would be refused — and if it
 * refuses anyway (the role changed since the page loaded) the controls go
 * away with a message instead of failing silently.
 *
 * Rules belong to one sensor, like everything else in the panel, so the page
 * lists and creates for the sensor on show. Editing and deleting stay with the
 * Respira team (the API offers neither).
 */
export function AlertsPage({
  config,
  stationId,
  stationName,
  role,
  kind,
  lang,
}: {
  config: InstitutionAlertConfig;
  stationId: number;
  stationName: string;
  role: InstitutionRole;
  kind: InstitutionKind;
  lang: Lang;
}) {
  const copy = useInstitutionCopy(lang);
  const [rules, setRules] = useState<RulesState>({ status: "loading" });
  // Set when the backend refuses a write as not-admin: the controls go away
  // for the rest of the visit, whatever `/me` said on the way in.
  const [refused, setRefused] = useState(false);
  const [formOpen, setFormOpen] = useState(false);
  const [togglingId, setTogglingId] = useState<number | null>(null);
  const [notice, setNotice] = useState("");
  const [problem, setProblem] = useState("");
  const newRuleRef = useRef<HTMLDivElement>(null);
  const canWrite = role === "admin" && !refused;

  const groups = config.sensitive_groups.map((group) =>
    Object.hasOwn(GROUP_COPY, group.key)
      ? copy[GROUP_COPY[group.key]]
      : group.label,
  );

  const load = useCallback(async () => {
    setRules({ status: "loading" });
    try {
      const items = await fetchAlertRules(stationId);
      setRules({ status: "ready", items: [...items].sort(byThreshold) });
    } catch (error) {
      if (error instanceof InstitutionApiError) {
        if (error.code === "unavailable") {
          setRules({ status: "unavailable" });
          return;
        }
        if (error.code === "unauthenticated") {
          setRules({ status: "expired" });
          return;
        }
      }
      setRules({ status: "error" });
    }
  }, [stationId]);

  // A different sensor is a different set of rules: start over, form closed.
  useEffect(() => {
    setFormOpen(false);
    setNotice("");
    setProblem("");
    void load();
  }, [load]);

  const refuse = () => {
    setRefused(true);
    setFormOpen(false);
    setProblem(copy.alertsForbidden);
  };

  const closeForm = () => {
    setFormOpen(false);
    // Back to the button that opened it, once it is drawn again.
    requestAnimationFrame(() =>
      newRuleRef.current?.querySelector("button")?.focus(),
    );
  };

  const created = (rule: InstitutionAlertRule) => {
    setRules((current) =>
      current.status === "ready"
        ? { ...current, items: [...current.items, rule].sort(byThreshold) }
        : current,
    );
    setProblem("");
    setNotice(rule.is_firing ? copy.alertsCreatedFiring : copy.alertsCreated);
    closeForm();
  };

  const toggle = async (rule: InstitutionAlertRule) => {
    if (togglingId != null) return;
    setTogglingId(rule.id);
    setNotice("");
    setProblem("");
    try {
      const updated = await setAlertRuleActive(rule.id, !rule.is_active);
      setRules((current) =>
        current.status === "ready"
          ? {
              ...current,
              items: current.items.map((item) =>
                item.id === updated.id ? updated : item,
              ),
            }
          : current,
      );
      setNotice(
        updated.is_active
          ? copy.alertsRuleResumedDone
          : copy.alertsRulePausedDone,
      );
    } catch (error) {
      if (error instanceof InstitutionApiError) {
        if (error.code === "unauthenticated") {
          window.location.assign(INSTITUTION_LOGIN_PATH);
          return;
        }
        if (isRoleRefusal(error)) {
          refuse();
          return;
        }
        if (error.code === "not_found") {
          // The rule is no longer the institution's (its contract ended, or
          // staff removed it): show the list as it now stands.
          setProblem(copy.alertsToggleError);
          void load();
          return;
        }
      }
      setProblem(copy.alertsToggleError);
    } finally {
      setTogglingId(null);
    }
  };

  const items = rules.status === "ready" ? rules.items : [];

  return (
    <div className="flex flex-wrap items-start gap-5">
      <div className="flex min-w-0 flex-[3_1_440px] flex-col gap-5">
        <PanelCard className="gap-3.5" labelledBy="panel-alert-rules">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <PanelTitle id="panel-alert-rules">
              {copy.alertsRulesTitle}
            </PanelTitle>
            {canWrite && rules.status === "ready" && !formOpen && (
              <div ref={newRuleRef}>
                <PanelButton onClick={() => setFormOpen(true)}>
                  <span aria-hidden="true">+</span>
                  {copy.alertsNewRule}
                </PanelButton>
              </div>
            )}
          </div>
          <p className="m-0 text-[14px] leading-[1.5] text-[#3E3A36]">
            {copy.alertsRulesIntro}
          </p>

          {/* Always in the DOM, so a message placed in it is announced. */}
          <p
            role="status"
            className="m-0 text-[13px] font-semibold text-[#245C2A] empty:hidden"
          >
            {notice}
          </p>
          {problem && (
            <p
              role="alert"
              className="m-0 text-[13px] font-semibold text-[#A3262A]"
            >
              {problem}
            </p>
          )}

          {formOpen && canWrite && (
            <AlertRuleForm
              stationId={stationId}
              stationName={stationName}
              existingThresholds={items.map((rule) => rule.threshold)}
              kind={kind}
              onCreated={created}
              onCancel={closeForm}
              onRefused={refuse}
              lang={lang}
            />
          )}

          {rules.status === "loading" && (
            <div className="flex flex-col gap-3">
              <Skeleton className="h-[120px] w-full rounded-[12px]" />
              <Skeleton className="h-[120px] w-full rounded-[12px]" />
              <span className="sr-only">{copy.loading}</span>
            </div>
          )}

          {rules.status === "error" && (
            <div role="alert" className="flex flex-col items-start gap-3">
              <PanelNotice title={copy.errorTitle} body={copy.errorBody} />
              <PanelButton variant="secondary" onClick={load}>
                {copy.retry}
              </PanelButton>
            </div>
          )}

          {rules.status === "expired" && (
            <div className="flex flex-col items-start gap-3">
              <PanelNotice
                title={copy.sessionExpiredTitle}
                body={copy.sessionExpiredBody}
              />
              <PanelButton
                variant="secondary"
                onClick={() => window.location.assign(INSTITUTION_LOGIN_PATH)}
              >
                {copy.goToLogin}
              </PanelButton>
            </div>
          )}

          {rules.status === "unavailable" && (
            <PanelNotice
              title={copy.alertsUnavailableTitle}
              body={copy.alertsUnavailableBody}
            />
          )}

          {rules.status === "ready" &&
            (items.length === 0 ? (
              !formOpen && (
                <PanelNotice
                  title={copy.alertsEmptyTitle}
                  body={
                    canWrite
                      ? copy.alertsEmptyBodyAdmin
                      : copy.alertsEmptyBodyMember
                  }
                />
              )
            ) : (
              <ul className="m-0 flex list-none flex-col gap-3 p-0">
                {items.map((rule) => (
                  <RuleRow
                    key={rule.id}
                    rule={rule}
                    canWrite={canWrite}
                    toggling={togglingId === rule.id}
                    busy={togglingId != null}
                    onToggle={() => toggle(rule)}
                    lang={lang}
                  />
                ))}
              </ul>
            ))}

          {rules.status === "ready" && (
            <p className="m-0 text-[13px] leading-[1.5] text-[#5C5752]">
              {canWrite ? copy.alertsEditByRespira : copy.alertsMemberNotice}
            </p>
          )}
        </PanelCard>

        {groups.length > 0 && (
          <div className="flex flex-col gap-1 rounded-[18px] bg-white px-5 py-4 md:px-6">
            <span className="text-[13px] font-bold">{copy.alertsGroups}</span>
            <span className="text-[13px] text-[#3E3A36]">
              {groups.join(" · ")}
            </span>
          </div>
        )}
      </div>

      <div className="min-w-0 flex-[2_1_360px]">
        <NotificationsPanel lang={lang} stationId={stationId} />
      </div>
    </div>
  );
}

// --- One rule ---------------------------------------------------------------

/** The notification as a follower's phone would show it. */
const previewBody = (body: string, stationName: string): string =>
  body.replaceAll("{station}", stationName);

function RuleRow({
  rule,
  canWrite,
  toggling,
  busy,
  onToggle,
  lang,
}: {
  rule: InstitutionAlertRule;
  canWrite: boolean;
  /** This rule's pause/resume is in flight. */
  toggling: boolean;
  /** Any rule's is: one change at a time. */
  busy: boolean;
  onToggle: () => void;
  lang: Lang;
}) {
  const copy = useInstitutionCopy(lang);
  const band = firingBand(rule.threshold);
  const level = levelName(copy, band);
  const recipients =
    rule.recipient_devices === 0
      ? copy.alertsRecipientsNone
      : rule.recipient_devices === 1
        ? copy.alertsRecipientsOne
        : format(copy.alertsRecipientsMany, { count: rule.recipient_devices });
  const lastSent = rule.last_notified_at
    ? format(copy.alertsRuleLastSent, {
        date: `${formatShortDate(rule.last_notified_at)} · ${formatTime(
          rule.last_notified_at,
        )}`,
      })
    : copy.alertsRuleNeverSent;

  return (
    <li
      className={`flex flex-col gap-2.5 rounded-[12px] border-2 px-3.5 py-3 ${
        rule.is_active
          ? "border-[#1B1B1A] bg-white"
          : "border-[#D9D2CC] bg-[#FBF9F7]"
      }`}
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="flex min-w-0 flex-col gap-0.5">
          <span className="flex items-center gap-2 text-[15px] font-bold">
            <Dot color={band != null ? AQI_SCALE[band] : "#EFEAE6"} size={12} />
            {format(copy.alertsRuleThreshold, { threshold: rule.threshold })}
          </span>
          {level && (
            <span className="pl-5 text-[12px] text-[#5C5752]">
              {format(copy.alertsFormThresholdLevel, { level })}
            </span>
          )}
        </div>
        <div className="flex shrink-0 flex-wrap gap-1.5">
          {rule.is_active && rule.is_firing && (
            <span className="rounded-full bg-[#FDE6D1] px-2.5 py-1 text-[12px] font-extrabold">
              {copy.alertsRuleFiring}
            </span>
          )}
          <span
            className={`rounded-full px-2.5 py-1 text-[12px] font-extrabold ${
              rule.is_active ? "bg-[#E3F8DF]" : "bg-[#EFEAE6]"
            }`}
          >
            {rule.is_active ? copy.alertsRuleActive : copy.alertsRulePaused}
          </span>
        </div>
      </div>

      <div className="flex flex-col gap-0.5 rounded-[10px] bg-[#F6F2EF] px-3 py-2.5">
        <Kicker>{copy.alertsPreviewLabel}</Kicker>
        <p className="m-0 break-words text-[14px] font-bold">
          {rule.push_title}
        </p>
        <p className="m-0 whitespace-pre-line break-words text-[13px] leading-[1.45] text-[#3E3A36]">
          {previewBody(rule.push_body, rule.station_name)}
        </p>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-2">
        <p className="m-0 text-[12px] text-[#5C5752]">
          <span title={copy.alertsRecipientsHelp}>{recipients}</span>
          {" · "}
          {lastSent}
        </p>
        {canWrite && (
          <PanelButton
            variant="secondary"
            onClick={onToggle}
            disabled={busy}
            className="ml-auto min-h-[36px] px-3.5 text-[12px]"
          >
            {toggling ? (
              copy.alertsRuleSaving
            ) : (
              <>
                <span aria-hidden="true">
                  {rule.is_active
                    ? copy.alertsRulePause
                    : copy.alertsRuleResume}
                </span>
                <span className="sr-only">
                  {format(
                    rule.is_active
                      ? copy.alertsRulePauseLabel
                      : copy.alertsRuleResumeLabel,
                    { threshold: rule.threshold },
                  )}
                </span>
              </>
            )}
          </PanelButton>
        )}
      </div>
    </li>
  );
}

// --- New rule ---------------------------------------------------------------

const FIELD =
  "w-full rounded-[10px] border-2 border-[#1B1B1A] bg-white px-3.5 py-3 text-[15px] text-[#1B1B1A] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#1B1B1A] disabled:opacity-60 aria-[invalid=true]:border-[#A3262A]";

type FieldErrors = Partial<
  Record<"threshold" | "push_title" | "push_body", string>
>;

function AlertRuleForm({
  stationId,
  stationName,
  existingThresholds,
  kind,
  onCreated,
  onCancel,
  onRefused,
  lang,
}: {
  stationId: number;
  stationName: string;
  /** This sensor's rules: a second one at the same threshold is refused. */
  existingThresholds: number[];
  kind: InstitutionKind;
  onCreated: (rule: InstitutionAlertRule) => void;
  onCancel: () => void;
  /** The backend said the caller is not an admin. */
  onRefused: () => void;
  lang: Lang;
}) {
  const copy = useInstitutionCopy(lang);
  const formId = useId();
  const thresholdId = useId();
  const titleId = useId();
  const bodyId = useId();
  const activeId = useId();
  const thresholdRef = useRef<HTMLInputElement>(null);
  // Strings, as inputs hold them; parsed on the way out.
  const [threshold, setThreshold] = useState("");
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [active, setActive] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [errors, setErrors] = useState<FieldErrors>({});
  const [formError, setFormError] = useState("");

  useEffect(() => {
    thresholdRef.current?.focus();
  }, []);

  const parsed = /^\d+$/.test(threshold.trim())
    ? Number(threshold.trim())
    : null;
  const inRange =
    parsed != null &&
    parsed >= ALERT_THRESHOLD_MIN &&
    parsed <= ALERT_THRESHOLD_MAX;
  const band = inRange ? firingBand(parsed) : null;
  const level = levelName(copy, band);

  // Mirrors the serializer so the common mistakes are caught without a round
  // trip, in the panel's language; the server stays the authority.
  const validate = (): FieldErrors => {
    const found: FieldErrors = {};
    if (!inRange) found.threshold = copy.alertsFormThresholdInvalid;
    else if (existingThresholds.includes(parsed))
      found.threshold = copy.alertsFormThresholdDuplicate;
    if (!title.trim()) found.push_title = copy.alertsFormTitleRequired;
    if (!body.trim()) found.push_body = copy.alertsFormBodyRequired;
    return found;
  };

  // The errors sit under their fields, so the first one is where to land.
  // On the next frame: after a server error the fields are still disabled
  // until `submitting` clears, and a disabled field cannot take focus.
  const focusFirstInvalid = (found: FieldErrors) => {
    const order: [keyof FieldErrors, string][] = [
      ["threshold", thresholdId],
      ["push_title", titleId],
      ["push_body", bodyId],
    ];
    const first = order.find(([field]) => found[field]);
    if (first) {
      requestAnimationFrame(() => document.getElementById(first[1])?.focus());
    }
  };

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (submitting) return;

    const found = validate();
    setErrors(found);
    setFormError("");
    if (Object.keys(found).length > 0 || parsed == null) {
      focusFirstInvalid(found);
      return;
    }

    setSubmitting(true);
    try {
      const rule = await createAlertRule({
        station: stationId,
        threshold: parsed,
        push_title: title.trim(),
        push_body: body.trim(),
        is_active: active,
      });
      onCreated(rule);
    } catch (error) {
      if (error instanceof InstitutionApiError) {
        if (error.code === "unauthenticated") {
          window.location.assign(INSTITUTION_LOGIN_PATH);
          return;
        }
        if (isRoleRefusal(error)) {
          onRefused();
          return;
        }
        if (error.code === "invalid") {
          // The backend's messages are English whatever the panel's language,
          // so they are mapped to ours by field. Range and blanks were checked
          // above; a threshold the server still refuses is a duplicate created
          // meanwhile, and a station it refuses is one no longer contracted.
          const { fieldErrors } = error;
          const next: FieldErrors = {};
          if (fieldErrors.threshold)
            next.threshold = copy.alertsFormThresholdDuplicate;
          if (fieldErrors.push_title)
            next.push_title = fieldErrors.push_title[0];
          if (fieldErrors.push_body) next.push_body = fieldErrors.push_body[0];
          setErrors(next);
          focusFirstInvalid(next);
          setFormError(
            fieldErrors.station
              ? copy.alertsFormStationError
              : Object.keys(next).length === 0
                ? copy.alertsFormError
                : "",
          );
          return;
        }
      }
      setFormError(copy.alertsFormError);
    } finally {
      setSubmitting(false);
    }
  };

  // An error answers the value it was raised for; editing the field retires it.
  const clearError = (field: keyof FieldErrors) =>
    setErrors((current) => {
      if (!current[field]) return current;
      const next = { ...current };
      delete next[field];
      return next;
    });

  const describedBy = (field: keyof FieldErrors, help: string) =>
    errors[field] ? `${help} ${formId}-${field}-error` : help;

  const fieldError = (field: keyof FieldErrors) =>
    errors[field] && (
      <span
        id={`${formId}-${field}-error`}
        className="text-[12px] font-semibold text-[#A3262A]"
      >
        {errors[field]}
      </span>
    );

  return (
    <form
      aria-labelledby={`${formId}-title`}
      className="flex flex-col gap-3 rounded-[12px] border-2 border-[#1B1B1A] bg-[#FBF9F7] px-4 py-4"
      onSubmit={handleSubmit}
      noValidate
    >
      <h3
        id={`${formId}-title`}
        className="m-0 font-serif text-[17px] font-black leading-tight"
      >
        {copy.alertsFormTitle}
      </h3>

      <p className="m-0 flex items-baseline gap-2.5 rounded-[10px] bg-[#F1ECE9] px-3 py-2 text-[13px]">
        <span className="text-[11px] font-bold uppercase tracking-[0.8px] text-[#5C5752]">
          {copy.alertsFormSensor}
        </span>
        <span className="font-semibold">{stationName}</span>
      </p>

      <div className="flex flex-col gap-1.5">
        <label htmlFor={thresholdId} className="text-[14px] font-bold">
          {copy.alertsFormThreshold}
        </label>
        <input
          ref={thresholdRef}
          id={thresholdId}
          type="number"
          inputMode="numeric"
          min={ALERT_THRESHOLD_MIN}
          max={ALERT_THRESHOLD_MAX}
          step={1}
          placeholder="100"
          className={`${FIELD} max-w-[10rem]`}
          value={threshold}
          onChange={(event) => {
            setThreshold(event.target.value);
            clearError("threshold");
          }}
          aria-invalid={errors.threshold ? true : undefined}
          aria-describedby={describedBy("threshold", `${thresholdId}-help`)}
          disabled={submitting}
          required
        />
        <span id={`${thresholdId}-help`} className="text-[12px] text-[#5C5752]">
          {band != null && level && (
            <span className="inline-flex items-center gap-1.5 font-semibold text-[#1B1B1A]">
              <Dot color={AQI_SCALE[band]} size={10} />
              {format(copy.alertsFormThresholdLevel, { level })}
            </span>
          )}{" "}
          {copy.alertsFormThresholdHelp}
        </span>
        {fieldError("threshold")}
      </div>

      <div className="flex flex-col gap-1.5">
        <label htmlFor={titleId} className="text-[14px] font-bold">
          {copy.alertsFormTitleLabel}
        </label>
        <input
          id={titleId}
          type="text"
          className={FIELD}
          value={title}
          maxLength={ALERT_TITLE_MAX_LENGTH}
          placeholder={
            kind === "colegio"
              ? copy.alertsFormTitlePlaceholderColegio
              : copy.alertsFormTitlePlaceholderIndustria
          }
          onChange={(event) => {
            setTitle(event.target.value);
            clearError("push_title");
          }}
          aria-invalid={errors.push_title ? true : undefined}
          aria-describedby={describedBy("push_title", `${titleId}-count`)}
          disabled={submitting}
          required
        />
        <span
          id={`${titleId}-count`}
          className="self-end text-[12px] text-[#5C5752]"
        >
          {title.length}/{ALERT_TITLE_MAX_LENGTH}
        </span>
        {fieldError("push_title")}
      </div>

      <div className="flex flex-col gap-1.5">
        <label htmlFor={bodyId} className="text-[14px] font-bold">
          {copy.alertsFormBodyLabel}
        </label>
        <textarea
          id={bodyId}
          rows={3}
          className={`${FIELD} resize-y`}
          value={body}
          maxLength={ALERT_BODY_MAX_LENGTH}
          placeholder={
            kind === "colegio"
              ? copy.alertsFormBodyPlaceholderColegio
              : copy.alertsFormBodyPlaceholderIndustria
          }
          onChange={(event) => {
            setBody(event.target.value);
            clearError("push_body");
          }}
          aria-invalid={errors.push_body ? true : undefined}
          aria-describedby={describedBy("push_body", `${bodyId}-help`)}
          disabled={submitting}
          required
        />
        <span
          id={`${bodyId}-help`}
          className="flex justify-between gap-3 text-[12px] text-[#5C5752]"
        >
          <span>{copy.alertsFormBodyHelp}</span>
          <span className="shrink-0">
            {body.length}/{ALERT_BODY_MAX_LENGTH}
          </span>
        </span>
        {fieldError("push_body")}
      </div>

      <div className="flex flex-col gap-1">
        <label
          htmlFor={activeId}
          className="flex items-center gap-2.5 text-[14px] font-semibold"
        >
          <input
            id={activeId}
            type="checkbox"
            className="h-5 w-5 accent-[#1B1B1A]"
            checked={active}
            onChange={(event) => setActive(event.target.checked)}
            disabled={submitting}
          />
          {copy.alertsFormActive}
        </label>
        {active && (
          <span className="pl-[30px] text-[12px] text-[#5C5752]">
            {copy.alertsFormImmediateHelp}
          </span>
        )}
      </div>

      {formError && (
        <p
          role="alert"
          className="m-0 text-[13px] font-semibold text-[#A3262A]"
        >
          {formError}
        </p>
      )}

      <div className="flex flex-wrap gap-2.5">
        <PanelButton type="submit" disabled={submitting}>
          {submitting ? copy.alertsFormSubmitting : copy.alertsFormSubmit}
        </PanelButton>
        <PanelButton
          variant="secondary"
          onClick={onCancel}
          disabled={submitting}
        >
          {copy.alertsFormCancel}
        </PanelButton>
      </div>
    </form>
  );
}
