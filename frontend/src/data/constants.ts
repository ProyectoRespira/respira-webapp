export const AQI_RANGES: [number, number][] = [
  [0, 50],
  [51, 100],
  [101, 150],
  [151, 200],
  [201, 300],
  [301, 400],
];
export const AQI_COLORS: string[] = [
  "#AFFAAF",
  "#FFEB7F",
  "#FBC189",
  "#F27474",
  "#B179B6",
  "#98334F",
];

/**
 * The fills of the public AQI scale: the bar under a station's reading
 * (`Slider.tsx`) and the level cards, i.e. Tailwind's `aqi.*.dark`. The
 * institution panel draws its bands with these too, so both read the same.
 */
export const AQI_SCALE_COLORS = [
  "#AFFAAF",
  "#FFE663",
  "#F9A756",
  "#ED3939",
  "#8F3F97",
  "#7E0023",
] as const;

export const EXCLUDED_STATIONS: number[] = [101];

export const MAP_FALLBACK = {
  center: { longitude: -57.65, latitude: -25.28 },
  zoom: 10.5,
  minZoom: 5.5,
  maxBounds: [
    [-67.0435297482847, -28.42576579802394],
    [-45.05865460568049, -17.608237804262302],
  ] as [[number, number], [number, number]],
};
