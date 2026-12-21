import {
  ENVIRONMENT_METRICS,
  type EnvironmentMetric,
  type EnvironmentPoint,
} from "../../../data/institution";
import type { Lang } from "../../../i18n/config";
import {
  format,
  useInstitutionCopy,
  type InstitutionCopyKey,
} from "../../../i18n/institution";
import { formatNumber, formatStamp } from "../../../utils/institution-readings";
import { PanelCard, PanelNotice, PanelTitle } from "./panel-ui";
import { Skeleton } from "./ui";
import { useEnvironment } from "./useEnvironment";

type Copy = ReturnType<typeof useInstitutionCopy>;

type MetricSpec = {
  label: InstitutionCopyKey;
  unit: (copy: Copy) => string;
  meaning: InstitutionCopyKey;
  decimals: number;
  /** VOC and NOx: the index is not a concentration, and the card says so. */
  isIndex?: boolean;
};

const METRICS: Record<EnvironmentMetric, MetricSpec> = {
  co2: {
    label: "environmentCo2",
    unit: () => "ppm",
    meaning: "environmentCo2Meaning",
    decimals: 0,
  },
  voc_index: {
    label: "environmentVoc",
    unit: (copy) => copy.environmentIndexUnit,
    meaning: "environmentVocMeaning",
    decimals: 0,
    isIndex: true,
  },
  nox_index: {
    label: "environmentNox",
    unit: (copy) => copy.environmentIndexUnit,
    meaning: "environmentNoxMeaning",
    decimals: 0,
    isIndex: true,
  },
  temperature_c: {
    label: "environmentTemperature",
    unit: () => "°C",
    meaning: "environmentTemperatureMeaning",
    decimals: 1,
  },
  humidity: {
    label: "environmentHumidity",
    unit: () => "%",
    meaning: "environmentHumidityMeaning",
    decimals: 0,
  },
};

/**
 * "Ambiente" on the Resumen (#330): CO2, VOC, NOx, temperature and humidity
 * from the sensor's latest hour, one card each.
 *
 * Neutral on purpose. The reference ranges for these measures are not decided
 * yet, so no value is coloured, rated or compared with a threshold: each card
 * says what it measures and nothing about whether the number is good.
 *
 * Shown only when the sensor has these readings — AirGradient sensors; the
 * FIUNA and MADES ones answer with no data — and only when the backend can
 * serve them. Otherwise the group is not drawn at all.
 */
export function EnvironmentCard({
  stationId,
  lang,
}: {
  stationId: number;
  lang: Lang;
}) {
  const copy = useInstitutionCopy(lang);
  const state = useEnvironment(stationId);

  if (state.status === "unavailable") return null;
  if (state.status === "ready" && !state.environment.has_data) return null;

  const latest =
    state.status === "ready" ? state.environment.latest : undefined;

  return (
    <PanelCard labelledBy="panel-environment-title">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <PanelTitle id="panel-environment-title">
          {copy.environmentTitle}
        </PanelTitle>
        {latest && (
          <span className="text-[13px] text-[#4A4541]">
            {format(copy.environmentUpdated, { stamp: formatStamp(latest.ts) })}
          </span>
        )}
      </div>
      <p className="m-0 text-[13px] text-[#4A4541]">
        {copy.environmentSubtitle}
      </p>

      {state.status === "error" ? (
        <PanelNotice title={copy.errorTitle} body={copy.errorBody} />
      ) : (
        <ul className="m-0 grid list-none grid-cols-1 gap-3 p-0 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-5">
          {ENVIRONMENT_METRICS.map((metric) =>
            latest ? (
              <MetricTile
                key={metric}
                metric={metric}
                point={latest}
                copy={copy}
                lang={lang}
              />
            ) : (
              <li key={metric}>
                <Skeleton className="h-[148px] w-full" />
              </li>
            ),
          )}
        </ul>
      )}
    </PanelCard>
  );
}

function MetricTile({
  metric,
  point,
  copy,
  lang,
}: {
  metric: EnvironmentMetric;
  point: EnvironmentPoint;
  copy: Copy;
  lang: Lang;
}) {
  const spec = METRICS[metric];
  const value = point[metric];
  const unit = spec.unit(copy);

  return (
    <li className="flex min-w-0 flex-col gap-1.5 rounded-[16px] bg-[#F7F4F1] px-4 py-3.5">
      <span className="text-[14px] font-extrabold">{copy[spec.label]}</span>
      {value != null ? (
        <p className="m-0 flex flex-wrap items-baseline gap-x-1.5">
          <span className="font-serif text-[26px] font-black leading-tight">
            {formatNumber(value, spec.decimals, lang)}
          </span>
          <span className="text-[12px] font-semibold text-[#4A4541]">
            {unit}
          </span>
        </p>
      ) : (
        <p className="m-0 font-serif text-[26px] font-black leading-tight">
          <span aria-hidden="true">—</span>
          <span className="sr-only">{copy.environmentNoValue}</span>
        </p>
      )}
      <p className="m-0 text-[12px] leading-snug text-[#3E3A36]">
        {copy[spec.meaning]}
      </p>
      {spec.isIndex && (
        <p className="m-0 text-[12px] font-semibold leading-snug text-[#3E3A36]">
          {copy.environmentIndexNote}
        </p>
      )}
    </li>
  );
}
