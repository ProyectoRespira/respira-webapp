import type { EnvironmentMetric } from "../../../data/institution";
import type { Lang } from "../../../i18n/config";
import { format, useInstitutionCopy } from "../../../i18n/institution";
import {
  ENVIRONMENT_MEASURES,
  MEASURE_SPECS,
  measureColor,
  measureLevel,
} from "../../../utils/institution-measures";
import { formatNumber, formatStamp } from "../../../utils/institution-readings";
import { PanelNotice } from "./panel-ui";
import { Skeleton } from "./ui";
import { useEnvironment } from "./useEnvironment";

type Copy = ReturnType<typeof useInstitutionCopy>;

// The latest hour counts as current for this long; older, the row says when
// it was measured, so a sensor that stopped reporting does not pass for live.
const STALE_AFTER_MS = 3 * 3_600_000;

/**
 * "Ambiente" on the Resumen (#330): CO2, VOC, NOx, temperature and humidity
 * from the sensor's latest hour, one button each, as in the design. Each
 * shows its value with a dot and level on that measure's scale (public AQI
 * palette) and opens Análisis on it. Where the institution has no Análisis
 * page they are plain values.
 *
 * Shown only when the sensor has these readings — AirGradient sensors; the
 * FIUNA and MADES ones answer with no data — and only when the backend can
 * serve them. Otherwise the row is not drawn at all.
 */
export function EnvironmentCard({
  stationId,
  onOpen,
  lang,
}: {
  stationId: number;
  onOpen: ((metric: EnvironmentMetric) => void) | undefined;
  lang: Lang;
}) {
  const copy = useInstitutionCopy(lang);
  const state = useEnvironment(stationId);

  if (state.status === "unavailable") return null;
  if (state.status === "ready" && !state.environment.has_data) return null;
  if (state.status === "error") {
    return <PanelNotice title={copy.errorTitle} body={copy.errorBody} />;
  }

  const latest =
    state.status === "ready" ? state.environment.latest : undefined;
  const stale =
    latest != null &&
    Date.now() - new Date(latest.ts).getTime() > STALE_AFTER_MS;

  return (
    <section
      aria-labelledby="panel-environment-title"
      className="flex flex-col gap-2"
    >
      <h2 id="panel-environment-title" className="sr-only">
        {copy.environmentTitle}
      </h2>
      <ul className="m-0 grid list-none grid-cols-[repeat(auto-fit,minmax(150px,1fr))] gap-3 p-0">
        {ENVIRONMENT_MEASURES.map((metric) => (
          <li key={metric} className="min-w-0">
            {latest ? (
              <MetricButton
                metric={metric}
                value={latest[metric]}
                onOpen={onOpen}
                copy={copy}
                lang={lang}
              />
            ) : (
              <Skeleton className="h-[72px] w-full rounded-[14px]" />
            )}
          </li>
        ))}
      </ul>
      {latest && stale && (
        <p className="m-0 text-[12px] text-[#4A4541]">
          {format(copy.measureLatest, { stamp: formatStamp(latest.ts) })}
        </p>
      )}
    </section>
  );
}

function MetricButton({
  metric,
  value,
  onOpen,
  copy,
  lang,
}: {
  metric: EnvironmentMetric;
  value: number | null;
  onOpen: ((metric: EnvironmentMetric) => void) | undefined;
  copy: Copy;
  lang: Lang;
}) {
  const spec = MEASURE_SPECS[metric];
  const level = value != null ? spec.levels[measureLevel(metric, value)] : null;

  const content = (
    <>
      <span
        aria-hidden="true"
        className="h-3 w-3 shrink-0 rounded-full border border-[#1B1B1A]"
        style={{
          backgroundColor:
            value != null ? measureColor(metric, value) : "#EFEAE6",
        }}
      />
      <span className="flex min-w-0 flex-col gap-px">
        <span className="text-[12px] font-bold text-[#4A4541]">
          {copy[spec.label]}
        </span>
        {value != null && level ? (
          <span className="flex flex-wrap items-baseline gap-x-1">
            <span className="font-serif text-[20px] font-black leading-tight">
              {formatNumber(value, spec.decimals, lang)}
            </span>
            <span className="text-[11px] text-[#5C5752]">
              {copy[spec.unit]} · {copy[level.name]}
            </span>
          </span>
        ) : (
          <span className="font-serif text-[20px] font-black leading-tight">
            <span aria-hidden="true">—</span>
            <span className="sr-only">{copy.environmentNoValue}</span>
          </span>
        )}
      </span>
    </>
  );

  const box =
    "flex min-h-[72px] w-full items-center gap-3 rounded-[14px] border-2 border-transparent bg-white px-3.5 py-3 text-left text-[#1B1B1A]";

  return onOpen ? (
    <button
      type="button"
      onClick={() => onOpen(metric)}
      className={`${box} hover:border-[#1B1B1A] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#1B1B1A]`}
    >
      {content}
    </button>
  ) : (
    <div className={box}>{content}</div>
  );
}
