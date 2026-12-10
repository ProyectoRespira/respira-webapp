// The panel's pages (#338). Each menu entry shows only its own section; the
// active one lives in the URL hash so it can be linked to and Back walks
// through the pages visited.
//
// Which of them an institution sees is set in the admin (`PanelSection` in
// backend/api/models.py): a page added here needs its key there too.
//
// Equipo is not here yet (#340): it has no API behind it.

import type { InstitutionCopyKey } from "../../../i18n/institution";

export const PANEL_PAGES = [
  "resumen",
  "analisis",
  "bitacora",
  "alertas",
  "descargas",
] as const;

export type PanelPage = (typeof PANEL_PAGES)[number];

export const PAGE_TITLE: Record<PanelPage, InstitutionCopyKey> = {
  resumen: "navSummary",
  analisis: "navAnalysis",
  bitacora: "navLog",
  alertas: "navAlerts",
  descargas: "navDownloads",
};

const isPanelPage = (id: string): id is PanelPage =>
  (PANEL_PAGES as readonly string[]).includes(id);

/**
 * The pages this institution gets, in the order the backend sends them.
 *
 * Staff choose them per institution type in the admin, and can adjust them
 * per institution; `/me` serves the result as `sections`. Without it (a
 * backend that predates sections) every page shows, as before. Keys this
 * build does not know yet are skipped, and with none left the summary stays,
 * so the panel always has a page to open.
 */
export const institutionPages = (
  sections: readonly string[] | null | undefined,
): PanelPage[] => {
  if (!sections) return [...PANEL_PAGES];
  const known = sections.filter(isPanelPage);
  return known.length > 0 ? known : ["resumen"];
};

/** The page a hash names, falling back to the summary for anything else. */
export const pageFromHash = (hash: string): PanelPage => {
  const id = hash.replace(/^#/, "");
  return isPanelPage(id) ? id : "resumen";
};
