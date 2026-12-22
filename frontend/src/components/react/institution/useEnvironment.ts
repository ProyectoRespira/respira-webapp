import { useEffect, useState } from "react";

import {
  ENVIRONMENT_METRICS,
  type EnvironmentPoint,
  type ReadingsPeriod,
  type SensorEnvironment,
} from "../../../data/institution";
import {
  InstitutionApiError,
  fetchEnvironment,
} from "../../../store/institution";

export type EnvironmentState =
  | { status: "loading" }
  | { status: "ready"; environment: SensorEnvironment }
  /**
   * Nothing to show, and nothing wrong: a backend without the endpoint (404)
   * or without the private data connection (503). The cards hide.
   */
  | { status: "unavailable" }
  | { status: "error" };

// One request per sensor and period for the life of the page, shared by
// whoever asks at the same time — the same arrangement as `useReadings`.
const cache = new Map<string, Promise<SensorEnvironment>>();

const finite = (value: unknown): number | null =>
  typeof value === "number" && Number.isFinite(value) ? value : null;

/** A well-formed hour, or null: an unplaceable `ts` or a non-number would break the cards. */
const sanitizePoint = (item: unknown): EnvironmentPoint | null => {
  const ts = (item as { ts?: unknown } | null)?.ts;
  if (typeof ts !== "string" || Number.isNaN(new Date(ts).getTime())) {
    return null;
  }
  const point = { ts } as EnvironmentPoint;
  for (const metric of ENVIRONMENT_METRICS) {
    point[metric] = finite((item as Record<string, unknown>)[metric]);
  }
  return point;
};

const sanitize = (station: number, payload: unknown): SensorEnvironment => {
  const body = (payload ?? {}) as Partial<Record<string, unknown>>;
  const latest = sanitizePoint(body.latest);
  const readings = (Array.isArray(body.readings) ? body.readings : []).flatMap(
    (item) => {
      const point = sanitizePoint(item);
      return point ? [point] : [];
    },
  );
  return {
    station,
    // Data means a latest hour the panel can show, whatever the flag says.
    has_data: body.has_data === true && latest != null,
    latest,
    readings,
  };
};

const load = (station: number, period?: ReadingsPeriod) => {
  const key = `${station}:${period ?? "default"}`;
  let pending = cache.get(key);
  if (!pending) {
    pending = fetchEnvironment(station, period).then((payload) =>
      sanitize(station, payload),
    );
    // A failure is not cached: the next visit to the page asks again.
    pending.catch(() => cache.delete(key));
    cache.set(key, pending);
  }
  return pending;
};

/**
 * CO2, VOC, NOx, temperature and humidity for one sensor (#330). Without
 * `period`, the default five days (enough for the Resumen's latest values);
 * Análisis asks for its chart's window.
 */
export function useEnvironment(
  station: number | null,
  period?: ReadingsPeriod,
): EnvironmentState {
  const [state, setState] = useState<EnvironmentState>({ status: "loading" });

  useEffect(() => {
    if (station == null) return;
    let active = true;
    setState({ status: "loading" });
    load(station, period)
      .then((environment) => {
        if (active) setState({ status: "ready", environment });
      })
      .catch((error) => {
        if (!active) return;
        setState(
          error instanceof InstitutionApiError &&
            (error.code === "unavailable" || error.status === 503)
            ? { status: "unavailable" }
            : { status: "error" },
        );
      });
    return () => {
      active = false;
    };
  }, [station, period]);

  return state;
}
