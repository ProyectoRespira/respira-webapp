// The seven measures of the panel's Análisis (#329, #330): the two particles
// and the five environment readings of AirGradient sensors.
//
// Each measure has its own scale: how many levels, where they start, what
// they are called, which colour they wear. Colours are always the public
// AQI palette (`LEVEL_COLORS`, `LEVEL_TINTS`), by level index, so a green
// square means the same on every chart of the site, whatever is measured.
//
// The particles keep their EPA breakpoints and MADES limits. The ranges for
// CO2, VOC and NOx are provisional (an open question of the product brief)
// and their copy says so; temperature and humidity use common comfort ranges.
//
// Plain data and copy keys, no strings: the language is the caller's.

import type { EnvironmentMetric } from "../data/institution";
import type { InstitutionCopyKey } from "../i18n/institution";
import {
  LEVEL_COLORS,
  LEVEL_TINTS,
  PARTICLES,
  PARTICLE_SCALES,
  particleLevel,
  type Particle,
} from "./institution-readings";

export type Measure = Particle | EnvironmentMetric;

export const ENVIRONMENT_MEASURES: EnvironmentMetric[] = [
  "co2",
  "voc_index",
  "nox_index",
  "temperature_c",
  "humidity",
];

export const MEASURES: Measure[] = [...PARTICLES, ...ENVIRONMENT_MEASURES];

export const isParticle = (measure: Measure): measure is Particle =>
  measure === "pm25" || measure === "pm10";

type Level = {
  /** Index into `LEVEL_COLORS` / `LEVEL_TINTS`: 0 green … 3 red. */
  color: number;
  name: InstitutionCopyKey;
  range: InstitutionCopyKey;
};

type MeasureSpec = {
  /** The tab's and chart's name. */
  label: InstitutionCopyKey;
  unit: InstitutionCopyKey;
  decimals: number;
  /** The chart never scales below this, so a calm week does not look alarming. */
  minChartMax: number;
  /** In the order the scale reads, low to high. */
  levels: Level[];
  /** Which of `levels` a value falls in. */
  levelOf: (value: number) => number;
  /** A reference line on the bars. The particles draw the MADES limit instead. */
  guide?: { value: number; label: InstitutionCopyKey };
};

/** `value <= cuts[0]` → 0, `<= cuts[1]` → 1, …, above the last → cuts.length. */
const byCuts =
  (cuts: number[]) =>
  (value: number): number => {
    const index = cuts.findIndex((cut) => value <= cut);
    return index === -1 ? cuts.length : index;
  };

/** Levels in AQI colour order, with copy keys named after the measure. */
const ladder = (prefix: string, count: number): Level[] =>
  Array.from({ length: count }, (_, index) => ({
    color: index,
    name: `${prefix}Level${index}` as InstitutionCopyKey,
    range: `${prefix}Range${index}` as InstitutionCopyKey,
  }));

const particleSpec = (particle: Particle): MeasureSpec => ({
  label: particle === "pm25" ? "measurePm25" : "measurePm10",
  unit: "unitMicrograms",
  decimals: PARTICLE_SCALES[particle].decimals,
  minChartMax: PARTICLE_SCALES[particle].minChartMax,
  levels: Array.from({ length: 4 }, (_, index) => ({
    color: index,
    name: `particleLevel${index}` as InstitutionCopyKey,
    range: `${particle}Range${index}` as InstitutionCopyKey,
  })),
  levelOf: (value) => particleLevel(particle, value),
});

export const MEASURE_SPECS: Record<Measure, MeasureSpec> = {
  pm25: particleSpec("pm25"),
  pm10: particleSpec("pm10"),
  co2: {
    label: "environmentCo2",
    unit: "unitPpm",
    decimals: 0,
    minChartMax: 1600,
    levels: ladder("co2", 4),
    levelOf: byCuts([800, 1000, 1500]),
    guide: { value: 1000, label: "chartGuideCo2" },
  },
  voc_index: {
    label: "environmentVoc",
    unit: "environmentIndexUnit",
    decimals: 0,
    minChartMax: 300,
    levels: ladder("voc", 4),
    levelOf: byCuts([150, 250, 400]),
    guide: { value: 100, label: "chartGuideVoc" },
  },
  nox_index: {
    label: "environmentNox",
    unit: "environmentIndexUnit",
    decimals: 0,
    minChartMax: 60,
    levels: ladder("nox", 3),
    levelOf: byCuts([20, 150]),
  },
  temperature_c: {
    label: "environmentTemperature",
    unit: "unitCelsius",
    decimals: 0,
    minChartMax: 40,
    levels: ladder("temp", 4),
    levelOf: byCuts([26, 30, 35]),
  },
  humidity: {
    label: "environmentHumidity",
    unit: "unitPercent",
    decimals: 0,
    minChartMax: 100,
    // Comfort sits in the middle: dry and very humid are both a mild warning,
    // so both wear the moderate colour and comfortable the good one.
    levels: [
      { color: 1, name: "humLevel0", range: "humRange0" },
      { color: 0, name: "humLevel1", range: "humRange1" },
      { color: 1, name: "humLevel2", range: "humRange2" },
    ],
    levelOf: (value) => (value < 30 ? 0 : value > 70 ? 2 : 1),
  },
};

/** The copy-key prefix of an environment measure: `co2What`, `tempTodo2`… */
export const ENVIRONMENT_PREFIX: Record<EnvironmentMetric, string> = {
  co2: "co2",
  voc_index: "voc",
  nox_index: "nox",
  temperature_c: "temp",
  humidity: "hum",
};

/** A value's level on its measure's scale. */
export const measureLevel = (measure: Measure, value: number): number =>
  MEASURE_SPECS[measure].levelOf(value);

/** The colour of a value: the public AQI palette, by the level's colour index. */
export const measureColor = (measure: Measure, value: number): string =>
  LEVEL_COLORS[
    MEASURE_SPECS[measure].levels[measureLevel(measure, value)].color
  ];

/** The light wash behind text about a value. */
export const measureTint = (measure: Measure, value: number): string =>
  LEVEL_TINTS[
    MEASURE_SPECS[measure].levels[measureLevel(measure, value)].color
  ];

/** Whether a value is in its scale's good (green) band. */
export const isGoodLevel = (measure: Measure, value: number): boolean =>
  MEASURE_SPECS[measure].levels[measureLevel(measure, value)].color === 0;
