// Shapes and constants for the institutional dashboard (RES-328).
//
// The types mirror the DRF serializers in `backend/api/serializers.py` field by
// field. They are written by hand rather than generated because the frontend
// consumes a handful of endpoints, not the whole schema — but they must be kept
// in step with those serializers when the backend changes.

/** Paths under the API root (`BACKEND_URL`, e.g. `/api`). */
export const INSTITUTION_ENDPOINTS = {
  // Implemented: RES-368 (auth) and RES-369 (dashboard).
  login: "/institution/login/",
  logout: "/institution/logout/",
  me: "/institution/me/",
  dashboard: "/institution/dashboard/",

  // Password recovery. Both are open (no session, by definition) and answer
  // 204; `passwordReset` answers 204 even for an address that is not
  // registered, so the UI must never treat its response as confirmation that
  // an account exists.
  passwordReset: "/institution/password-reset/",
  passwordResetConfirm: "/institution/password-reset/confirm/",
  // "¿Sos nuevo en la plataforma?": asks for the invitation link again. Open
  // and always 204, like `passwordReset`. At the API root under `auth/`, not
  // under `/institution/`.
  activate: "/auth/activate/",

  // Implemented in RES-370. Note it is registered at the API root
  // (`/action-logs/`), not nested under `/institution/`: the router entry is
  // `router.register(r"action-logs", ActionLogViewSet, ...)`. The institution is
  // resolved from the session, so no id ever travels in the path.
  actionLogs: "/action-logs/",

  // The events an action can respond to. Read-only: alerts are produced by the
  // platform, never authored by an institution.
  alerts: "/institution/alerts/",

  // What the platform sent *about* the sensor, as opposed to what the
  // institution did about it. Merges the AQI-triggered alerts and the manual
  // announcements server-side, so this is one paginated, ordered feed.
  notifications: "/institution/notifications/",

  // The months that actually have readings, for the report's month selector.
  reportMonths: "/institution/report/months/",
  monthlyReport: "/institution/report/monthly/",
  rawExport: "/institution/export/",

  // Hourly PM2.5/PM10 for one sensor (#322). Newer than the rest: a backend
  // that predates it answers 404, which the panel reads as "not deployed yet"
  // and hides the particle blocks rather than showing an error.
  readings: "/institution/readings/",

  // CO2, VOC, NOx, temperature and humidity for one sensor (#330), from the
  // private institutional data. 404 (a backend that predates it) and 503
  // (private data not configured there) both hide the cards.
  environment: "/institution/environment/",

  // The institution's own alert rules (#336): list, create, and
  // `{id}/pause/` / `{id}/resume/`. Top-level like `actionLogs`. Members read;
  // only admins write, and the backend answers a member's write with 403.
  alertRules: "/alert-rules/",

  // Who has access to the panel, and inviting one more person (#337). GET
  // lists, POST invites; only an admin may POST.
  team: "/institution/team/",
} as const;

// --- Institution ------------------------------------------------------------

export type ContractStatus = "draft" | "active" | "expired" | "cancelled";

export type InstitutionContract = {
  id: number;
  station: number;
  station_name: string;
  contract_status: ContractStatus;
  start_date: string;
  end_date: string | null;
  monthly_fee: string | null;
  signed_contract_url: string;
};

export type Institution = {
  id: number;
  legal_name: string;
  display_name: string;
  /** The type's code ("colegio", "industria", …); "" without a type. */
  institution_type: string;
  /**
   * The panel pages to show, in order, as set in the admin for the type or
   * the institution. Optional because a backend that predates it sends
   * nothing; read it through `institutionPages`, which then shows them all.
   */
  sections?: string[];
  contact_name: string;
  contact_email: string;
  contact_phone: string;
  address: string;
  city: string;
  /**
   * The first contracted sensor, or null when none is.
   *
   * Kept alongside `contracts` for the single-sensor shape the panel was built
   * around; anything that has to account for several reads `contracts`.
   */
  contract: InstitutionContract | null;
  /**
   * Every sensor the institution leases, by station name.
   *
   * Optional because a backend that predates multi-sensor support sends
   * nothing, which is why the helpers below fall back to `contract` rather
   * than reading this field directly.
   */
  contracts?: InstitutionContract[];
  /**
   * The caller's role inside the institution (#314). Optional because a
   * backend that predates roles sends nothing; read it through
   * `institutionRole`, which treats that as `admin` — the only role there was.
   */
  role?: InstitutionRole | null;
  /**
   * The MADES reference limits for particles (#333), in µg/m³. Absent on an
   * older backend, which hides every block that compares against them; a
   * `null` value inside means MADES sets no such limit (Res. 259/2015 has no
   * annual one for PM10) and is shown as "Sin límite MADES", never replaced
   * by a number of our own.
   */
  limits?: ParticleLimits;
  /**
   * Who is signed in, for the sidebar's user card. Optional and nullable
   * because a backend that predates it sends nothing; read it through
   * `institutionUserLabel`, which keeps the card as it was in that case.
   */
  user?: InstitutionUser | null;
};

export type InstitutionUser = {
  email: string;
  /** "" when the account has no name set. */
  full_name: string;
};

export type InstitutionRole = "admin" | "member";

export type ParticleLimit = { h24: number | null; annual: number | null };

export type ParticleLimits = {
  pm25?: ParticleLimit;
  pm10?: ParticleLimit;
};

/** `role ?? "admin"`: anything that is not explicitly a member keeps full access. */
export const institutionRole = (
  institution: Institution | null | undefined,
): InstitutionRole => (institution?.role === "member" ? "member" : "admin");

/**
 * The name to show for the signed-in person: their full name, or the email
 * when the account has none (invited users often start without one). `null`
 * when the backend does not say who it is, so the card shows only the role.
 */
export const institutionUserLabel = (
  institution: Institution | null | undefined,
): string | null => {
  const user = institution?.user;
  if (!user) return null;
  return user.full_name?.trim() || user.email?.trim() || null;
};

/**
 * Which set of texts the panel speaks in, from the type's code: `colegio`
 * reads as a school, and anything else — other types, or none — as
 * `industria`, the panel's main audience. The other school spellings are
 * what the field held while it was free text, kept for a backend that still
 * sends that.
 */
export type InstitutionKind = "industria" | "colegio";

// `school` is what the backend's own fixtures and tests store for a colegio.
const SCHOOL_TYPES = new Set(["colegio", "educativa", "escuela", "school"]);

export const institutionKind = (
  institution: Institution | null | undefined,
): InstitutionKind =>
  SCHOOL_TYPES.has(institution?.institution_type?.trim().toLowerCase() ?? "")
    ? "colegio"
    : "industria";

/**
 * The institution's contracts, whichever shape the backend answered with.
 *
 * Not exported: the fallback to the older single-`contract` payload is an
 * implementation detail of `contractForStation` below, which is what callers
 * actually need. Widen it to an export when something needs the whole list.
 */
const institutionContracts = (
  institution: Institution | null | undefined,
): InstitutionContract[] => {
  if (!institution) return [];
  if (institution.contracts?.length) return institution.contracts;
  return institution.contract ? [institution.contract] : [];
};

/** The contract covering one station, for labelling a selected sensor. */
export const contractForStation = (
  institution: Institution | null | undefined,
  stationId: number | null | undefined,
): InstitutionContract | null => {
  if (stationId == null) return null;
  return (
    institutionContracts(institution).find(
      (contract) => contract.station === stationId,
    ) ?? null
  );
};

/** The name to show in the top bar: `display_name` is optional in the model. */
export const institutionName = (institution: Institution): string =>
  institution.display_name || institution.legal_name;

// --- Dashboard --------------------------------------------------------------

export type DashboardLocation = {
  city: string | null;
  specific_location: string | null;
  latitude: number | null;
  longitude: number | null;
};

export type DashboardSensor = {
  id: number;
  name: string;
  status: "online" | "offline";
  location: DashboardLocation;
  last_measurement_at: string | null;
  /**
   * Whether the raw CSV export exists for this sensor.
   *
   * The export is read live from the AirGradient API, so sensors from the other
   * networks (FIUNA, MADES) have no raw history to serve and the endpoint can
   * only 404 for them. Optional because a backend that predates the field sends
   * nothing; treat a missing value as `true` so the download does not vanish
   * from panels served by an older deployment.
   */
  supports_raw_export?: boolean;
  /** The device model (#334), e.g. an AirGradient model. Absent on older backends. */
  model?: string | null;
};

export type DashboardAirQuality = {
  aqi: number;
  category: string;
  category_label: string;
  message: string;
  recommendations: string[];
};

export type DashboardHistoryPoint = {
  date: string;
  /** Null on days the sensor reported nothing — the chart must skip these. */
  aqi: number | null;
};

export type SensitiveGroup = {
  key: string;
  label: string;
  emoji: string;
};

export type InstitutionAlertConfig = {
  is_enabled: boolean;
  alert_threshold: number | null;
  sensitive_groups: SensitiveGroup[];
};

/** One option in the sensor selector: enough to label it and ask for it. */
export type DashboardAvailableSensor = {
  id: number;
  name: string;
  /**
   * The sensor's current AQI (#334). Absent on an older backend, which drops
   * the circle from the list; null when the sensor has no reading to rate.
   */
  aqi?: number | null;
};

/** The latest particle concentrations, in µg/m³ (#322). */
export type DashboardCurrent = {
  pm25: number | null;
  pm10: number | null;
};

export type InstitutionDashboard = {
  sensor: DashboardSensor;
  /**
   * Every sensor this institution may switch to, the current one included.
   *
   * Optional for the same reason as `Institution.contracts`: a backend that
   * predates multi-sensor support sends nothing, and a panel reading it as an
   * empty list would hide the sensor it is already showing.
   */
  available_sensors?: DashboardAvailableSensor[];
  /** Null until the sensor reports its first measurement. */
  air_quality: DashboardAirQuality | null;
  history: DashboardHistoryPoint[];
  alert_config: InstitutionAlertConfig;
  /**
   * "Now" for each particle (#322). Always an object on a current backend,
   * with nulls when there is no reading; absent only on one that predates it,
   * where the panel falls back to the newest hourly reading.
   */
  current?: DashboardCurrent;
};

// --- Hourly readings --------------------------------------------------------

export type ReadingsPeriod = "24h" | "7d" | "30d";

/**
 * One hour of particles, oldest first; `ts` is the start of the hour, with its
 * offset (`-03:00`, Paraguay's fixed time). A gap is an hour with both values
 * null — the series stays contiguous (24, 168 or 720 points) so charts draw it
 * as a gap. The last hour is usually null because it is still in progress, so
 * it is never read as "now": that is `InstitutionDashboard.current`.
 */
export type SensorReading = {
  ts: string;
  pm25: number | null;
  pm10: number | null;
};

export type SensorReadings = {
  station: number;
  period: ReadingsPeriod;
  readings: SensorReading[];
};

// --- Environment ------------------------------------------------------------

/**
 * The environmental metrics, named as the API sends them. Units: `co2` ppm,
 * `temperature_c` °C, `humidity` % (relative). `voc_index` and `nox_index` are
 * Sensirion indices from 1 to 500 where 100 is the sensor's own average over
 * the last 24 hours: not concentrations, and without a unit.
 */
export type EnvironmentMetric =
  | "co2"
  | "voc_index"
  | "nox_index"
  | "temperature_c"
  | "humidity";

export const ENVIRONMENT_METRICS: readonly EnvironmentMetric[] = [
  "co2",
  "voc_index",
  "nox_index",
  "temperature_c",
  "humidity",
];

/** One hour; `ts` is its start, with the `-03:00` offset. Any value may be null. */
export type EnvironmentPoint = { ts: string } & Record<
  EnvironmentMetric,
  number | null
>;

/**
 * A sensor's environmental readings (#330). Only AirGradient sensors have
 * them: any other answers `has_data: false` and a null `latest`.
 */
export type SensorEnvironment = {
  station: number;
  has_data: boolean;
  /** The newest hour with data, however old; null when there is none. */
  latest: EnvironmentPoint | null;
  /** The last 5 days, hourly, oldest first; gaps are hours of nulls. */
  readings: EnvironmentPoint[];
};

/**
 * The sensors to offer in the selector, falling back to the one on show.
 *
 * A single-sensor institution and an older backend both land on a one-entry
 * list, which is what lets the selector hide itself on `length < 2` without
 * either case having to be special-cased.
 */
export const dashboardSensors = (
  dashboard: InstitutionDashboard,
): DashboardAvailableSensor[] =>
  dashboard.available_sensors?.length
    ? dashboard.available_sensors
    : [{ id: dashboard.sensor.id, name: dashboard.sensor.name }];

// --- Action log -------------------------------------------------------------

/** An air-quality event the platform recorded for the institution's sensor. */
export type InstitutionAlert = {
  id: number;
  station: number;
  station_name: string;
  aqi_value: number;
  /** The threshold in force when it fired, copied so later edits don't rewrite history. */
  alert_threshold: number | null;
  triggered_at: string;
  resolved_at: string | null;
  is_resolved: boolean;
};

export type ActionLog = {
  id: number;
  institution: number;
  institution_name: string;
  station: number;
  station_name: string;
  /** The alert this action responded to, when it responded to one. */
  alert: number | null;
  /** The same alert expanded, so a list can be rendered without a second request. */
  alert_detail: InstitutionAlert | null;
  /** Server-assigned (`auto_now_add`); never sent by the client. */
  timestamp: string;
  note: string;
  /**
   * The AQI when the action was logged (#335). Absent on an older backend;
   * null for entries written before the field existed.
   */
  aqi?: number | null;
};

/**
 * What the client may send on create.
 *
 * `institution` and `timestamp` are deliberately absent: the viewset assigns
 * them from the session and rejects client-supplied values.
 */
export type ActionLogDraft = {
  station: number;
  note: string;
  alert?: number | null;
};

// --- Sensor notifications ---------------------------------------------------

/** Which feed a notification came from; see `InstitutionNotification`. */
export type NotificationType = "aqi" | "general";

/**
 * One notification the platform sent about the institution's sensor.
 *
 * Mirrors `InstitutionNotificationSerializer`, which normalises two backend
 * models into this one shape: `InstitutionAlert` for the AQI-triggered ones and
 * `PushBroadcast` for the manual announcements.
 *
 * Everything AQI-specific is nullable, because a manual announcement has no
 * reading behind it. Read `type` rather than testing those fields for presence.
 */
export type InstitutionNotification = {
  /** Prefixed by source (`"alert-12"`, `"broadcast-7"`): the two tables number rows independently. */
  id: string;
  type: NotificationType;
  title: string;
  body: string;
  sent_at: string;
  /** Null on an institution-wide announcement, which names no single station. */
  station: number | null;
  station_name: string | null;
  /** Null on every general notification. */
  aqi: number | null;
  /** A key of `CATEGORY_EMOJI` / `AQI_LEVELS`, e.g. `"unhealthy"`. */
  aqi_category: string | null;
  aqi_category_label: string | null;
  alert_threshold: number | null;
  /** The `InstitutionAlert` behind it, so it can be tied to an action's alert. */
  alert: number | null;
};

// --- Team -------------------------------------------------------------------

/** `invited` until the person chooses a password through the invitation link. */
export type TeamMemberStatus = "active" | "invited";

/** One person with access to the institution's panel (`TeamMemberSerializer`). */
export type TeamMember = {
  /** The account's UUID. */
  id: string;
  email: string;
  first_name: string;
  last_name: string;
  /** "" when neither name is set, which is common for an invited person. */
  full_name: string;
  role: InstitutionRole;
  status: TeamMemberStatus;
  date_joined: string;
};

/** What an invite answers with: the person, and whether the email went out. */
export type TeamInviteResult = TeamMember & {
  /**
   * `false` when the person already had access (nothing is sent) or when the
   * email could not be delivered; the account exists either way.
   */
  invitation_sent: boolean;
};

/** What the client sends to invite someone. Only the email is required. */
export type TeamInviteDraft = {
  email: string;
  first_name: string;
  last_name: string;
  role: InstitutionRole;
};

/** The `User` columns' limits, which the invite serializer checks too. */
export const TEAM_EMAIL_MAX_LENGTH = 254;
export const TEAM_NAME_MAX_LENGTH = 150;

export type Paginated<T> = {
  count: number;
  next: string | null;
  previous: string | null;
  results: T[];
};

/** Matches `note = models.TextField()` with the serializer's non-empty check. */
export const ACTION_NOTE_MAX_LENGTH = 1000;

// --- Alert rules ------------------------------------------------------------

/**
 * One of the institution's alert rules (#336): when its sensor's AQI rises
 * strictly above `threshold`, the sensor's followers in the mobile app get
 * `push_title` / `push_body`, once per episode.
 */
export type InstitutionAlertRule = {
  id: number;
  station: number;
  station_name: string;
  threshold: number;
  push_title: string;
  /** `{station}` is replaced with the sensor's name when it is sent. */
  push_body: string;
  /** `false` while paused: the sender skips it. */
  is_active: boolean;
  /**
   * It has notified and the air has not fallen back below the re-arm band
   * yet, so it will not notify again until it does.
   */
  is_firing: boolean;
  last_notified_at: string | null;
  /**
   * Who receives it: devices following the sensor in the app that can get a
   * push. Followers are anonymous, so a count is all there is.
   */
  recipient_devices: number;
  created_at: string;
  updated_at: string;
};

/** What the panel sends to create a rule; `institution` comes from the session. */
export type AlertRuleDraft = {
  station: number;
  threshold: number;
  push_title: string;
  push_body: string;
  is_active: boolean;
};

/**
 * The serializer's bounds: AQI tops out at 500 and a rule fires strictly
 * above its threshold, so 500 could never fire and 0 would always.
 */
export const ALERT_THRESHOLD_MIN = 1;
export const ALERT_THRESHOLD_MAX = 499;
/** `push_title = CharField(max_length=100)`, `push_body = TextField(max_length=500)`. */
export const ALERT_TITLE_MAX_LENGTH = 100;
export const ALERT_BODY_MAX_LENGTH = 500;
