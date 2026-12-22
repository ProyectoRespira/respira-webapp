import { useState, type KeyboardEvent, type MouseEvent } from "react";

import type { Lang } from "../../../i18n/config";
import {
  format,
  useInstitutionCopy,
  type InstitutionCopyKey,
} from "../../../i18n/institution";
import {
  MEASURE_SPECS,
  measureColor,
  measureLevel,
  type Measure,
} from "../../../utils/institution-measures";
import {
  EMPTY_CELL,
  chartMax,
  formatDayLabel,
  formatHour,
  formatNumber,
  mean,
  type HeatRow,
} from "../../../utils/institution-readings";

/** One bar: an hour, or a day's average on the 30-day view. */
export type ChartBar = {
  ts: string;
  value: number | null;
  /** What the tooltip says the bar is: `lun 17/11 · 09:00`. */
  when: string;
};

export type ChartTick = { index: number; label: string };

/**
 * A reference line across the bars, with its label. `value: null` keeps the
 * label without a line: the particles say so when MADES sets no 24 h limit.
 */
export type ChartGuide = { value: number | null; label: string };

const PLOT_HEIGHT = 280;

type Copy = ReturnType<typeof useInstitutionCopy>;

/** A value's level name on its measure's scale. */
const levelName = (copy: Copy, measure: Measure, value: number): string =>
  copy[
    MEASURE_SPECS[measure].levels[measureLevel(measure, value)]
      .name as InstitutionCopyKey
  ];

/**
 * Bars over time with a reference line (the MADES limit for the particles,
 * a guide for CO2 and VOC) and the average drawn across (#329, #330).
 *
 * Plain elements rather than a chart library: the design is a column of
 * coloured bars, two reference lines and a tooltip, and owning the markup is
 * what lets every bar take its level colour and the plot follow the panel's
 * type and spacing without overriding a library's theme.
 *
 * Reachable by keyboard: the plot takes focus and the arrow keys walk the
 * bars, announcing each one through a polite live region.
 */
export function ParticleBars({
  measure,
  label,
  title,
  bars,
  ticks,
  guide,
  lang,
}: {
  measure: Measure;
  label: string;
  title: string;
  bars: ChartBar[];
  ticks: ChartTick[];
  /** The reference line, or `undefined` for none (no label either). */
  guide: ChartGuide | undefined;
  lang: Lang;
}) {
  const copy = useInstitutionCopy(lang);
  const [hover, setHover] = useState<number | null>(null);
  const spec = MEASURE_SPECS[measure];
  const unit = copy[spec.unit];
  const limit = guide?.value ?? null;

  const values = bars.map((bar) => bar.value);
  const max = chartMax(spec.minChartMax, values, limit);
  const average = mean(values);
  const peak = Math.max(
    0,
    ...values.filter((value): value is number => value != null),
  );
  const decimals = spec.decimals;
  const top = (value: number) =>
    PLOT_HEIGHT - (Math.min(value, max) / max) * PLOT_HEIGHT;
  const yTicks = [0, 0.25, 0.5, 0.75, 1].map((share) => max * share);
  const n = bars.length;

  const indexAt = (event: MouseEvent<HTMLDivElement>) => {
    const rect = event.currentTarget.getBoundingClientRect();
    return Math.max(
      0,
      Math.min(
        n - 1,
        Math.floor(((event.clientX - rect.left) / rect.width) * n),
      ),
    );
  };

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const step: Record<string, number> = { ArrowRight: 1, ArrowLeft: -1 };
    if (event.key in step) {
      event.preventDefault();
      setHover((current) =>
        Math.max(0, Math.min(n - 1, (current ?? n - 1) + step[event.key])),
      );
    } else if (event.key === "Home" || event.key === "End") {
      event.preventDefault();
      setHover(event.key === "Home" ? 0 : n - 1);
    }
  };

  const hovered = hover != null && hover < n ? bars[hover] : null;
  const describe = (bar: ChartBar) =>
    `${bar.when}: ${
      bar.value != null
        ? `${formatNumber(bar.value, decimals, lang)} ${unit} · ${levelName(
            copy,
            measure,
            bar.value,
          )}`
        : copy.chartNoReading
    }`;

  return (
    <div className="grid grid-cols-[40px_minmax(0,1fr)] gap-x-2 md:grid-cols-[52px_minmax(0,1fr)] md:gap-x-2.5">
      <div
        aria-hidden="true"
        className="relative"
        style={{ height: PLOT_HEIGHT }}
      >
        {yTicks.map((value) => (
          <span
            key={value}
            className="absolute right-0 -translate-y-1/2 text-[12px] text-[#5C5752]"
            style={{ top: top(value) }}
          >
            {formatNumber(value, 0, lang)}
          </span>
        ))}
      </div>

      <div
        tabIndex={0}
        role="group"
        aria-label={format(copy.chartSummary, {
          title,
          avg: average != null ? formatNumber(average, decimals, lang) : "—",
          max: formatNumber(peak, decimals, lang),
          unit,
        })}
        onMouseMove={(event) => setHover(indexAt(event))}
        onMouseLeave={() => setHover(null)}
        onKeyDown={onKeyDown}
        onBlur={() => setHover(null)}
        className="relative cursor-crosshair border-b-2 border-[#1B1B1A] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-[#1B1B1A]"
        style={{ height: PLOT_HEIGHT }}
      >
        {yTicks.slice(1, -1).map((value) => (
          <span
            key={value}
            aria-hidden="true"
            className="absolute inset-x-0 h-px bg-[#EEE8E3]"
            style={{ top: top(value) }}
          />
        ))}

        <div
          aria-hidden="true"
          className="absolute inset-0 flex items-end"
          style={{ gap: n > 100 ? 1 : n > 30 ? 3 : 6 }}
        >
          {bars.map((bar, index) => (
            <span
              key={bar.ts}
              className="min-w-0 flex-1 rounded-t-[2px]"
              style={{
                height:
                  bar.value == null
                    ? 0
                    : `${Math.max(0.5, (Math.min(bar.value, max) / max) * 100)}%`,
                backgroundColor:
                  bar.value != null
                    ? measureColor(measure, bar.value)
                    : "transparent",
                opacity: hover === null || hover === index ? 1 : 0.5,
              }}
            />
          ))}
        </div>

        {limit != null && (
          <span
            aria-hidden="true"
            className="absolute inset-x-0 border-t-2 border-dashed border-[#3B6FB6]"
            style={{ top: top(limit) }}
          />
        )}
        {guide && (
          <span
            aria-hidden="true"
            className="absolute left-2 -translate-y-1/2 whitespace-nowrap rounded-md bg-[#DCE8F8] px-2 py-[3px] text-[11px] font-extrabold text-[#1F4A86]"
            style={{ top: limit != null ? top(limit) : 14 }}
          >
            {guide.label}
          </span>
        )}

        {average != null && (
          <>
            <span
              aria-hidden="true"
              className="absolute inset-x-0 border-t-2 border-dotted border-[#1B1B1A]"
              style={{ top: top(average) }}
            />
            <span
              aria-hidden="true"
              className="absolute right-0 -translate-y-1/2 whitespace-nowrap rounded-md bg-[#1B1B1A] px-2.5 py-[3px] text-[11px] font-extrabold text-white"
              style={{ top: top(average) }}
            >
              {format(copy.chartAverage, {
                value: `${formatNumber(average, decimals, lang)} ${unit}`,
              })}
            </span>
          </>
        )}

        {hovered && hover != null && (
          <div
            aria-hidden="true"
            className="pointer-events-none absolute top-2.5 z-10 flex min-w-[150px] flex-col gap-[3px] rounded-[10px] border-2 border-[#1B1B1A] bg-white px-3 py-2.5"
            style={{
              left: `${((hover + 0.5) / n) * 100}%`,
              transform:
                (hover + 0.5) / n > 0.6
                  ? "translateX(calc(-100% - 10px))"
                  : "translateX(10px)",
            }}
          >
            <span className="text-[12px] text-[#5C5752]">{hovered.when}</span>
            <span className="font-serif text-[19px] font-black">
              {hovered.value != null
                ? `${formatNumber(hovered.value, decimals, lang)} ${unit}`
                : copy.chartNoReading}
            </span>
            {hovered.value != null && (
              <span className="inline-flex items-center gap-1.5 text-[12px] font-bold">
                <span
                  className="h-2.5 w-2.5 rounded-[3px]"
                  style={{
                    backgroundColor: measureColor(measure, hovered.value),
                  }}
                />
                {levelName(copy, measure, hovered.value)}
              </span>
            )}
          </div>
        )}
        <p aria-live="polite" className="sr-only">
          {hovered ? `${label} · ${describe(hovered)}` : ""}
        </p>
      </div>

      <div />
      <div aria-hidden="true" className="relative h-[26px]">
        {/* With more than five labels every other one hides on a phone,
            where seven day names would run into each other. */}
        {ticks.map((tick, position) => (
          <span
            key={tick.index}
            className={`absolute top-2 -translate-x-1/2 whitespace-nowrap text-[11px] font-semibold text-[#4A4541] md:text-[12px] ${
              ticks.length > 5 && position % 2 ? "hidden sm:block" : ""
            }`}
            style={{ left: `${((tick.index + 0.5) / n) * 100}%` }}
          >
            {tick.label}
          </span>
        ))}
      </div>
    </div>
  );
}

/**
 * The last seven days as a 7 × 24 grid, one square per hour, coloured by
 * level (#329). A CSS grid rather than a heat-map package: Nivo's heatmap is
 * not installed, and the grid is a few lines.
 *
 * Reachable by keyboard like the bars: the grid takes focus, the arrow keys
 * walk the hours (left, right) and the days (up, down), and each square is
 * announced through a polite live region. The mouse gets the same reading as
 * a tooltip on each square.
 *
 * Scrolls sideways inside its own box on a phone, where 24 columns would
 * otherwise shrink below a tappable size.
 */
export function ParticleHeatMap({
  measure,
  label,
  rows,
  lang,
}: {
  measure: Measure;
  label: string;
  rows: HeatRow[];
  lang: Lang;
}) {
  const copy = useInstitutionCopy(lang);
  const [cursor, setCursor] = useState<{ row: number; hour: number } | null>(
    null,
  );
  const { decimals, unit: unitKey } = MEASURE_SPECS[measure];
  const unit = copy[unitKey];
  const hourLabels = Array.from({ length: 24 }, (_, hour) =>
    hour % 6 === 0 ? `${hour} h` : hour === 23 ? "23" : "",
  );

  const describe = (rowIndex: number, hour: number) => {
    const value = rows[rowIndex].cells[hour];
    return `${formatDayLabel(rows[rowIndex].ts, lang)} · ${formatHour(hour)}: ${
      value != null
        ? `${formatNumber(value, decimals, lang)} ${unit} · ${levelName(
            copy,
            measure,
            value,
          )}`
        : copy.chartNoReading
    }`;
  };

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (!rows.length) return;
    const moves: Record<string, [number, number]> = {
      ArrowRight: [0, 1],
      ArrowLeft: [0, -1],
      ArrowDown: [1, 0],
      ArrowUp: [-1, 0],
    };
    const clamp = (value: number, max: number) =>
      Math.max(0, Math.min(max, value));
    if (event.key in moves) {
      event.preventDefault();
      const [dRow, dHour] = moves[event.key];
      // The first key press lands on the newest day's last hour, as the bars
      // start from the newest bar.
      setCursor((current) =>
        current == null
          ? { row: rows.length - 1, hour: 23 }
          : {
              row: clamp(current.row + dRow, rows.length - 1),
              hour: clamp(current.hour + dHour, 23),
            },
      );
    } else if (event.key === "Home" || event.key === "End") {
      event.preventDefault();
      setCursor((current) => ({
        row: current?.row ?? rows.length - 1,
        hour: event.key === "Home" ? 0 : 23,
      }));
    }
  };

  const active = cursor != null && cursor.row < rows.length ? cursor : null;

  return (
    <div className="flex flex-col gap-3">
      <div className="overflow-x-auto p-1">
        <div
          tabIndex={0}
          role="group"
          aria-label={format(copy.heatSummary, { measure: label })}
          onKeyDown={onKeyDown}
          onBlur={() => setCursor(null)}
          className="grid min-w-[520px] grid-cols-[64px_minmax(0,1fr)] items-center gap-x-2.5 gap-y-[5px] rounded focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#1B1B1A]"
        >
          <span aria-hidden="true" />
          <div
            aria-hidden="true"
            className="grid text-[11px] font-bold text-[#5C5752]"
            style={{ gridTemplateColumns: "repeat(24, minmax(0, 1fr))" }}
          >
            {hourLabels.map((text, hour) => (
              <span key={hour}>{text}</span>
            ))}
          </div>
          {rows.map((row, rowIndex) => {
            const day = formatDayLabel(row.ts, lang);
            return (
              <div key={row.ts} aria-hidden="true" className="contents">
                <span className="text-[13px] font-bold">{day}</span>
                <div
                  className="grid gap-[3px]"
                  style={{ gridTemplateColumns: "repeat(24, minmax(0, 1fr))" }}
                >
                  {row.cells.map((value, hour) => {
                    const selected =
                      active?.row === rowIndex && active.hour === hour;
                    return (
                      <span
                        key={hour}
                        title={describe(rowIndex, hour)}
                        className={`h-8 rounded-[5px] ${
                          selected
                            ? "outline outline-2 outline-offset-1 outline-[#1B1B1A]"
                            : ""
                        }`}
                        style={{
                          backgroundColor:
                            value != null
                              ? measureColor(measure, value)
                              : EMPTY_CELL,
                        }}
                      />
                    );
                  })}
                </div>
              </div>
            );
          })}
          <p aria-live="polite" className="sr-only">
            {active ? `${label} · ${describe(active.row, active.hour)}` : ""}
          </p>
        </div>
      </div>
      <p className="m-0 text-[13px] text-[#4A4541]">{copy.heatNote}</p>
    </div>
  );
}
