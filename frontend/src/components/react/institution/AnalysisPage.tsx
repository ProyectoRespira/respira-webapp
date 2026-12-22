import { useId, useRef, useState, type KeyboardEvent } from "react";

import type {
  DashboardCurrent,
  EnvironmentMetric,
  EnvironmentPoint,
  InstitutionKind,
  ParticleLimits,
  ReadingsPeriod,
  SensorReading,
} from "../../../data/institution";
import type { Lang } from "../../../i18n/config";
import {
  format,
  useInstitutionCopy,
  type InstitutionCopyKey,
} from "../../../i18n/institution";
import {
  ENVIRONMENT_PREFIX,
  MEASURES,
  MEASURE_SPECS,
  isGoodLevel,
  isParticle,
  measureColor,
  measureLevel,
  type Measure,
} from "../../../utils/institution-measures";
import {
  LEVEL_COLORS,
  LEVEL_TINTS,
  PARTICLES,
  bestAndWorstHour,
  dailyBuckets,
  formatDayLabel,
  formatDayMonth,
  formatHour,
  formatNumber,
  formatReadingDay,
  formatReadingMoment,
  formatStamp,
  heatRows,
  hourlyProfile,
  latestValue,
  mean,
  median,
  pyHour,
  type Particle,
  type SeriesPoint,
} from "../../../utils/institution-readings";
import {
  ParticleBars,
  ParticleHeatMap,
  type ChartBar,
  type ChartGuide,
  type ChartTick,
} from "./ParticleChart";
import {
  Dot,
  Kicker,
  PanelCard,
  PanelNotice,
  PanelTitle,
  SegmentedControl,
} from "./panel-ui";
import { Skeleton } from "./ui";
import { useEnvironment, type EnvironmentState } from "./useEnvironment";
import { useReadings, type ReadingsState } from "./useReadings";

type Copy = ReturnType<typeof useInstitutionCopy>;
type View = "time" | "hour";

/** One measure's series, whichever endpoint it came from. */
type Point = SeriesPoint<"value">;
type Series =
  | { status: "loading" | "unavailable" | "error" }
  | { status: "ready"; points: Point[] };

const key = (value: string) => value as InstitutionCopyKey;

const particleSeries = (state: ReadingsState, particle: Particle): Series =>
  state.status === "ready"
    ? {
        status: "ready",
        points: state.readings.map((reading: SensorReading) => ({
          ts: reading.ts,
          value: reading[particle],
        })),
      }
    : { status: state.status };

const environmentSeries = (
  state: EnvironmentState,
  metric: EnvironmentMetric,
): Series =>
  state.status === "ready"
    ? {
        status: "ready",
        points: state.environment.readings.map((point: EnvironmentPoint) => ({
          ts: point.ts,
          value: point[metric],
        })),
      }
    : { status: state.status };

const hasValues = (points: Point[]) =>
  points.some((point) => point.value != null);

/**
 * Análisis (#329, #330): one measure at a time — how it is now and what to do
 * about it, one chart with two views, and three figures for the week.
 *
 * PM2.5 and PM10 always; CO2, VOC, NOx, temperature and humidity too when the
 * sensor reports them (AirGradient sensors). Each measure colours by its own
 * scale in the public AQI palette (`utils/institution-measures`).
 *
 * Mean and median are computed here from the hourly series: up to 30 days of
 * hours is a few hundred numbers, which needs no precomputed table.
 */
export function AnalysisPage({
  stationId,
  current,
  limits,
  kind,
  measure: requested,
  onMeasureChange,
  lang,
}: {
  stationId: number;
  current: DashboardCurrent | undefined;
  limits: ParticleLimits | undefined;
  kind: InstitutionKind;
  /** The measure on show; the Resumen's environment row can choose it. */
  measure: Measure;
  onMeasureChange: (measure: Measure) => void;
  lang: Lang;
}) {
  const copy = useInstitutionCopy(lang);
  const [view, setView] = useState<View>("time");
  const [period, setPeriod] = useState<ReadingsPeriod>("7d");
  const panelId = useId();

  // The latest environment values (the same request the Resumen made) decide
  // whether the environment tabs exist at all.
  const environment = useEnvironment(stationId);
  const environmentLatest =
    environment.status === "ready" && environment.environment.has_data
      ? environment.environment.latest
      : null;
  const measures: Measure[] = environmentLatest ? MEASURES : PARTICLES;
  const measure = measures.includes(requested) ? requested : "pm25";
  const particle = isParticle(measure) ? measure : null;
  const metric = isParticle(measure) ? null : measure;

  // Every hook runs on every render; the ones the measure does not need get
  // no station and stay idle.
  const pmWeek = useReadings(stationId, "7d");
  const pmRange = useReadings(particle ? stationId : null, period);
  const envWeek = useEnvironment(metric ? stationId : null, "7d");
  const envRange = useEnvironment(metric ? stationId : null, period);

  if (pmWeek.status === "unavailable") {
    return (
      <PanelNotice
        title={copy.analysisUnavailableTitle}
        body={copy.analysisUnavailableBody}
      />
    );
  }
  if (pmWeek.status === "error") {
    return <PanelNotice title={copy.errorTitle} body={copy.errorBody} />;
  }

  const pmWeekReadings = pmWeek.status === "ready" ? pmWeek.readings : [];
  // `current` is the authority on "now" for the particles; the newest hourly
  // reading stands in only on a backend that does not send it. The
  // environment's "now" is its latest hour, however old, shown with its time.
  const nowOf = (which: Measure): number | null =>
    isParticle(which)
      ? current
        ? (current[which] ?? null)
        : latestValue(pmWeekReadings, which)
      : (environmentLatest?.[which] ?? null);

  const week = particle
    ? particleSeries(pmWeek, particle)
    : environmentSeries(envWeek, metric as EnvironmentMetric);
  const range = particle
    ? particleSeries(pmRange, particle)
    : environmentSeries(envRange, metric as EnvironmentMetric);
  const weekPoints = week.status === "ready" ? week.points : [];

  const spec = MEASURE_SPECS[measure];
  const label = copy[spec.label];
  let guide: ChartGuide | undefined;
  if (particle) {
    const limit = limits ? (limits[particle]?.h24 ?? null) : undefined;
    guide =
      limit === undefined
        ? undefined
        : {
            value: limit,
            label:
              limit != null
                ? format(copy.chartLimit, {
                    value: formatNumber(limit, 0, lang),
                  })
                : copy.chartNoLimit,
          };
  } else if (spec.guide) {
    guide = { value: spec.guide.value, label: copy[spec.guide.label] };
  }

  return (
    <div className="flex flex-col gap-5">
      <MeasureTabs
        measures={measures}
        measure={measure}
        onChange={onMeasureChange}
        nowOf={nowOf}
        panelId={panelId}
        copy={copy}
        lang={lang}
      />

      <div
        id={panelId}
        role="tabpanel"
        aria-label={label}
        className="flex flex-col gap-5"
      >
        {particle && pmWeek.status === "loading" ? (
          <Skeleton className="h-[220px] w-full rounded-[18px]" />
        ) : (
          <NowAndTodo
            measure={measure}
            now={nowOf(measure)}
            stamp={metric ? (environmentLatest?.ts ?? null) : null}
            kind={kind}
            copy={copy}
            lang={lang}
          />
        )}

        <PanelCard labelledBy={`${panelId}-chart`} className="gap-[18px]">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <PanelTitle id={`${panelId}-chart`}>
              {format(
                copy[
                  view === "hour"
                    ? "chartTitleHeat"
                    : period === "24h"
                      ? "chartTitle24h"
                      : period === "7d"
                        ? "chartTitle7d"
                        : "chartTitle30d"
                ],
                { measure: label },
              )}
            </PanelTitle>
            <div className="flex flex-wrap gap-2.5">
              <SegmentedControl
                label={copy.chartView}
                value={view}
                onChange={setView}
                options={[
                  { id: "time", label: copy.chartViewTime },
                  { id: "hour", label: copy.chartViewHour },
                ]}
              />
              {view === "time" && (
                <SegmentedControl
                  label={copy.chartPeriod}
                  value={period}
                  onChange={setPeriod}
                  options={[
                    { id: "24h", label: copy.period24h },
                    { id: "7d", label: copy.period7d },
                    { id: "30d", label: copy.period30d },
                  ]}
                />
              )}
            </div>
          </div>

          {view === "time" ? (
            <TimeChart
              measure={measure}
              period={period}
              series={range}
              guide={guide}
              copy={copy}
              lang={lang}
            />
          ) : week.status === "loading" ? (
            <Skeleton className="h-[300px] w-full" />
          ) : week.status !== "ready" ? (
            <PanelNotice title={copy.errorTitle} body={copy.errorBody} />
          ) : !hasValues(weekPoints) ? (
            <PanelNotice
              title={copy.analysisEmptyTitle}
              body={copy.analysisEmptyBody}
            />
          ) : (
            <ParticleHeatMap
              measure={measure}
              label={label}
              rows={heatRows(weekPoints, "value")}
              lang={lang}
            />
          )}

          <ScalePills measure={measure} now={nowOf(measure)} copy={copy} />
        </PanelCard>

        {week.status === "ready" &&
          hasValues(weekPoints) &&
          (particle ? (
            <ParticleInsights
              particle={particle}
              points={weekPoints}
              limits={limits}
              copy={copy}
              lang={lang}
            />
          ) : (
            <EnvironmentInsights
              metric={metric as EnvironmentMetric}
              points={weekPoints}
              copy={copy}
              lang={lang}
            />
          ))}
      </div>
    </div>
  );
}

// --- Tabs -------------------------------------------------------------------

function MeasureTabs({
  measures,
  measure,
  onChange,
  nowOf,
  panelId,
  copy,
  lang,
}: {
  measures: Measure[];
  measure: Measure;
  onChange: (measure: Measure) => void;
  nowOf: (measure: Measure) => number | null;
  panelId: string;
  copy: Copy;
  lang: Lang;
}) {
  const refs = useRef<(HTMLButtonElement | null)[]>([]);

  // Arrow keys move between tabs and select, as the tabs pattern expects.
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const index = measures.indexOf(measure);
    const next =
      event.key === "ArrowRight"
        ? (index + 1) % measures.length
        : event.key === "ArrowLeft"
          ? (index - 1 + measures.length) % measures.length
          : null;
    if (next == null) return;
    event.preventDefault();
    onChange(measures[next]);
    refs.current[next]?.focus();
  };

  return (
    <div
      role="tablist"
      aria-label={copy.measureTabs}
      onKeyDown={onKeyDown}
      className="flex flex-wrap gap-1.5 rounded-[14px] border-2 border-[#1B1B1A] bg-white p-1.5"
    >
      {measures.map((which, index) => {
        const selected = which === measure;
        const now = nowOf(which);
        return (
          <button
            key={which}
            ref={(element) => {
              refs.current[index] = element;
            }}
            type="button"
            role="tab"
            aria-selected={selected}
            aria-controls={panelId}
            tabIndex={selected ? 0 : -1}
            onClick={() => onChange(which)}
            className={`flex min-h-[52px] flex-[1_1_110px] items-center justify-center gap-2 rounded-[10px] px-3 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#1B1B1A] ${
              selected ? "bg-[#1B1B1A] text-white" : "text-[#1B1B1A]"
            }`}
          >
            {now != null && (
              <Dot
                color={measureColor(which, now)}
                border={selected ? "#FFFFFF" : "#1B1B1A"}
              />
            )}
            <span className="text-[14px] font-extrabold">
              {copy[MEASURE_SPECS[which].label]}
            </span>
            {now != null && (
              <span className="text-[13px] font-medium opacity-80">
                {formatNumber(now, MEASURE_SPECS[which].decimals, lang)}
              </span>
            )}
          </button>
        );
      })}
    </div>
  );
}

// --- Now / what to do -------------------------------------------------------

/** The copy keys of a measure's explanation and advice. */
const measureCopy = (measure: Measure, kind: InstitutionKind) => {
  if (isParticle(measure)) {
    const who = kind === "colegio" ? "Colegio" : "Industria";
    const todoParticle = measure === "pm25" ? "Pm25" : "Pm10";
    return {
      todo: (level: number) => key(`todo${who}${todoParticle}${level}`),
      what: key(`${measure}What`),
      why: key(`${measure}Why`),
      source: key("particleSource"),
      toggle: null,
    };
  }
  const prefix = ENVIRONMENT_PREFIX[measure];
  return {
    todo: (level: number) => key(`${prefix}Todo${level}`),
    what: key(`${prefix}What`),
    why: key(`${prefix}Why`),
    source: key(`${prefix}Source`),
    toggle: key(`${prefix}WhatToggle`),
  };
};

function NowAndTodo({
  measure,
  now,
  stamp,
  kind,
  copy,
  lang,
}: {
  measure: Measure;
  now: number | null;
  /** When `now` was measured, for the environment: it may be hours old. */
  stamp: string | null;
  kind: InstitutionKind;
  copy: Copy;
  lang: Lang;
}) {
  const spec = MEASURE_SPECS[measure];
  const level = now != null ? measureLevel(measure, now) : null;
  const band = level != null ? spec.levels[level] : null;
  const label = copy[spec.label];
  const keys = measureCopy(measure, kind);

  return (
    <section className="flex flex-wrap items-stretch gap-5">
      <div
        className="flex min-w-0 flex-[1_1_280px] flex-col gap-2.5 rounded-[18px] border-2 border-[#1B1B1A] p-6"
        style={{
          backgroundColor: band != null ? LEVEL_TINTS[band.color] : "#F6F2EF",
        }}
      >
        <Kicker className="tracking-[1px] text-[#1B1B1A]">
          {format(copy.measureNow, { measure: label })}
        </Kicker>
        <p className="m-0 flex items-baseline gap-2">
          <span className="font-serif text-[54px] font-black leading-none">
            {now != null ? formatNumber(now, spec.decimals, lang) : "—"}
          </span>
          <span className="text-[16px] font-bold">{copy[spec.unit]}</span>
        </p>
        {band != null && (
          <span className="inline-flex items-center gap-1.5 self-start rounded-full border-2 border-[#1B1B1A] bg-white px-3 py-[5px] text-[13px] font-extrabold">
            <span
              aria-hidden="true"
              className="h-2.5 w-2.5 rounded-full"
              style={{ backgroundColor: LEVEL_COLORS[band.color] }}
            />
            {copy[band.name]}
          </span>
        )}
        {stamp && (
          <span className="text-[12px] font-semibold text-[#3E3A36]">
            {format(copy.measureLatest, { stamp: formatStamp(stamp) })}
          </span>
        )}
      </div>

      <div className="flex min-w-0 flex-[2_1_460px] flex-col justify-center gap-3 rounded-[18px] bg-white p-6">
        <Kicker className="tracking-[1px]">{copy.measureTodo}</Kicker>
        <p className="m-0 font-serif text-[20px] font-bold leading-[1.35] md:text-[22px]">
          {level != null ? copy[keys.todo(level)] : copy.analysisEmptyBody}
        </p>
        <details className="mt-1 border-t border-[#EEE8E3] pt-2.5">
          <summary className="cursor-pointer rounded text-[14px] font-bold text-[#245C2A] focus-visible:outline focus-visible:outline-2 focus-visible:outline-[#245C2A]">
            {keys.toggle
              ? copy[keys.toggle]
              : format(copy.measureWhatToggle, { measure: label })}
          </summary>
          <div className="flex flex-col gap-2 pt-2.5 text-[14px] leading-[1.55] text-[#3E3A36]">
            <p className="m-0">{copy[keys.what]}</p>
            <p className="m-0">{copy[keys.why]}</p>
            <p className="m-0 text-[12px] text-[#5C5752]">
              {copy[keys.source]}
            </p>
          </div>
        </details>
      </div>
    </section>
  );
}

// --- Bars over time ---------------------------------------------------------

function TimeChart({
  measure,
  period,
  series,
  guide,
  copy,
  lang,
}: {
  measure: Measure;
  period: ReadingsPeriod;
  series: Series;
  guide: ChartGuide | undefined;
  copy: Copy;
  lang: Lang;
}) {
  if (series.status === "loading")
    return <Skeleton className="h-[306px] w-full" />;
  if (series.status !== "ready") {
    return <PanelNotice title={copy.errorTitle} body={copy.errorBody} />;
  }
  if (!hasValues(series.points)) {
    return (
      <PanelNotice
        title={copy.analysisEmptyTitle}
        body={copy.analysisEmptyBody}
      />
    );
  }

  const label = copy[MEASURE_SPECS[measure].label];
  let bars: ChartBar[];
  let ticks: ChartTick[];
  if (period === "30d") {
    // Thirty days of hours would be 720 hairlines: the long view is one bar
    // per day, the day's average.
    const days = dailyBuckets(series.points, "value", 30);
    bars = days.map((day) => ({
      ts: day.ts,
      value: day.average,
      when: `${formatReadingDay(day.ts, lang)} · ${copy.chartDayAverage}`,
    }));
    ticks = [...new Set([0, 7, 14, 21, bars.length - 1])]
      .filter((index) => index >= 0 && index < bars.length)
      .map((index) => ({ index, label: formatDayMonth(bars[index].ts) }));
  } else {
    bars = series.points.map((point) => ({
      ts: point.ts,
      value: point.value,
      when: formatReadingMoment(point.ts, lang),
    }));
    ticks =
      period === "24h"
        ? bars.flatMap((bar, index) =>
            index % 6 === 0 || index === bars.length - 1
              ? [{ index, label: formatHour(pyHour(bar.ts)) }]
              : [],
          )
        : // One label per day, at its noon.
          bars.flatMap((bar, index) =>
            pyHour(bar.ts) === 12
              ? [{ index, label: formatDayLabel(bar.ts, lang) }]
              : [],
          );
  }

  return (
    <ParticleBars
      measure={measure}
      label={label}
      title={label}
      bars={bars}
      ticks={ticks}
      guide={guide}
      lang={lang}
    />
  );
}

// --- Scale ------------------------------------------------------------------

function ScalePills({
  measure,
  now,
  copy,
}: {
  measure: Measure;
  now: number | null;
  copy: Copy;
}) {
  const { levels } = MEASURE_SPECS[measure];
  const current = now != null ? measureLevel(measure, now) : null;
  return (
    <div className="flex flex-wrap items-center gap-2 pt-1">
      <Kicker className="mr-1 tracking-[0.6px]">{copy.scaleTitle}</Kicker>
      <ul className="m-0 flex list-none flex-wrap gap-2 p-0">
        {levels.map((level, index) => {
          const active = index === current;
          return (
            <li
              key={level.name}
              aria-current={active ? "true" : undefined}
              className={`inline-flex items-center gap-2 rounded-full px-3 py-1.5 text-[12px] ${
                active
                  ? "border-2 border-[#1B1B1A]"
                  : "border border-[#E6DFD9] bg-white"
              }`}
              style={
                active
                  ? { backgroundColor: LEVEL_TINTS[level.color] }
                  : undefined
              }
            >
              <span
                aria-hidden="true"
                className="h-3 w-3 rounded-[3px] border border-[#1B1B1A]"
                style={{ backgroundColor: LEVEL_COLORS[level.color] }}
              />
              <b>{copy[level.name]}</b>
              <span className="text-[#4A4541]">{copy[level.range]}</span>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

// --- Figures ----------------------------------------------------------------

type InsightCard = { kicker: string; big: string; text: string };

function InsightCards({ cards }: { cards: InsightCard[] }) {
  return (
    <section className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,240px),1fr))] gap-5">
      {cards.map((card) => (
        <div
          key={card.kicker}
          className="flex flex-col gap-1.5 rounded-[18px] bg-white px-[22px] py-5"
        >
          <Kicker>{card.kicker}</Kicker>
          <p className="m-0 font-serif text-[24px] font-black md:text-[26px]">
            {card.big}
          </p>
          <p className="m-0 text-[13px] leading-[1.45] text-[#3E3A36]">
            {card.text}
          </p>
        </div>
      ))}
    </section>
  );
}

function ParticleInsights({
  particle,
  points,
  limits,
  copy,
  lang,
}: {
  particle: Particle;
  points: Point[];
  limits: ParticleLimits | undefined;
  copy: Copy;
  lang: Lang;
}) {
  const values = points.map((point) => point.value);
  const average = mean(values);
  const middle = median(values);
  const hours = bestAndWorstHour(hourlyProfile(points, "value"));
  const limit = limits?.[particle];
  const h24 = limit?.h24 ?? null;
  // Only finished days count: today's average so far is not a 24-hour one.
  const daysOver =
    h24 != null
      ? dailyBuckets(points, "value").filter(
          (day) => day.complete && day.average != null && day.average > h24,
        ).length
      : null;

  const cards: InsightCard[] = [
    {
      kicker: copy.insightMeanTitle,
      big: `${average != null ? formatNumber(average, 1, lang) : "—"} / ${
        middle != null ? formatNumber(middle, 1, lang) : "—"
      }`,
      text: copy.insightMeanBody,
    },
  ];

  if (limits) {
    cards.push({
      kicker: copy.insightLimitTitle,
      big:
        daysOver == null
          ? copy.insightNoLimit
          : daysOver === 1
            ? copy.insightDaysOverOne
            : format(copy.insightDaysOver, { count: daysOver }),
      text: [
        h24 != null
          ? format(copy.insightLimitBody, { limit: formatNumber(h24, 0, lang) })
          : copy.insightLimitBodyNone,
        limit?.annual != null
          ? format(copy.insightAnnual, {
              limit: formatNumber(limit.annual, 0, lang),
            })
          : copy.insightAnnualNone,
      ].join(" "),
    });
  }

  if (hours) {
    cards.push({
      kicker: copy.insightHoursTitle,
      big: format(copy.insightBestHour, { hour: formatHour(hours.best) }),
      text: format(copy.insightWorstHour, { hour: formatHour(hours.worst) }),
    });
  }

  return <InsightCards cards={cards} />;
}

/**
 * The week of an environment measure in three figures, as the design sets
 * them per measure: how often it needed action, where it sits, and its best
 * and worst hours of the day.
 */
function EnvironmentInsights({
  metric,
  points,
  copy,
  lang,
}: {
  metric: EnvironmentMetric;
  points: Point[];
  copy: Copy;
  lang: Lang;
}) {
  const prefix = ENVIRONMENT_PREFIX[metric];
  const values = points
    .map((point) => point.value)
    .filter((value): value is number => value != null);
  const total = values.length;
  const countOf = (test: (value: number) => boolean) =>
    values.filter(test).length;
  const good = countOf((value) => isGoodLevel(metric, value));
  const pct = (count: number) =>
    total ? formatNumber((count / total) * 100, 0, lang) : "0";
  const whole = (value: number) => formatNumber(value, 0, lang);
  const low = Math.min(...values);
  const high = Math.max(...values);

  const goodCard: InsightCard = {
    kicker: copy.insightGoodTitle,
    big: format(copy.insightPercent, { pct: pct(good) }),
    text: format(copy.insightGoodBody, { total, count: good }),
  };

  const first: Record<EnvironmentMetric, InsightCard[]> = {
    co2: [
      {
        kicker: copy.co2HoursTitle,
        big: format(copy.insightHourCount, {
          count: countOf((value) => value > 1000),
        }),
        text: copy.co2HoursBody,
      },
      goodCard,
    ],
    voc_index: [
      {
        kicker: copy.vocUsualTitle,
        big: whole(mean(values) ?? 0),
        text: copy.vocUsualBody,
      },
      goodCard,
    ],
    nox_index: [
      {
        kicker: copy.noxPeakTitle,
        big: whole(high),
        text: copy.noxPeakBody,
      },
      goodCard,
    ],
    temperature_c: [
      {
        kicker: copy.tempHotTitle,
        big: format(copy.insightHourCount, {
          count: countOf((value) => value > 30),
        }),
        text: copy.tempHotBody,
      },
      {
        kicker: copy.insightMinMaxTitle,
        big: `${whole(low)}° / ${whole(high)}°`,
        text: copy.tempMinMaxBody,
      },
    ],
    humidity: [
      {
        kicker: copy.humComfortTitle,
        big: format(copy.insightPercent, { pct: pct(good) }),
        text: format(copy.humComfortBody, { total, count: good }),
      },
      {
        kicker: copy.insightMinMaxTitle,
        big: `${whole(low)} / ${whole(high)} %`,
        text: copy.humMinMaxBody,
      },
    ],
  };

  const cards = [...first[metric]];
  const hours = bestAndWorstHour(hourlyProfile(points, "value"));
  if (hours) {
    cards.push({
      kicker: copy.insightHoursTitle,
      big: format(copy[key(`${prefix}HourBest`)], {
        hour: formatHour(hours.best),
      }),
      text: `${format(copy[key(`${prefix}HourWorst`)], {
        hour: formatHour(hours.worst),
      })} ${copy.insightHoursNote}`,
    });
  }

  return <InsightCards cards={cards} />;
}
