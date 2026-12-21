// The panel's pages (#338). Each menu entry shows only its own section; the
// active one lives in the URL hash so it can be linked to and Back walks
// through the pages visited.
//
// Which sections an institution sees is set in the admin (`PanelSection` in
// backend/api/models.py): a section added here needs its key there too.
// Equipo (#340) is not one of them: it follows the caller's role, not the
// institution's configuration, so it is appended for admins only.

import type { InstitutionRole } from "../../../data/institution";
import type { InstitutionCopyKey } from "../../../i18n/institution";

const SECTION_PAGES = [
  "resumen",
  "analisis",
  "bitacora",
  "alertas",
  "descargas",
] as const;

/** The Team page: admins only, whatever sections the institution has. */
export const TEAM_PAGE = "equipo" as const;

export const PANEL_PAGES = [...SECTION_PAGES, TEAM_PAGE] as const;

export type PanelPage = (typeof PANEL_PAGES)[number];

export const PAGE_TITLE: Record<PanelPage, InstitutionCopyKey> = {
  resumen: "navSummary",
  analisis: "navAnalysis",
  bitacora: "navLog",
  alertas: "navAlerts",
  descargas: "navDownloads",
  equipo: "navTeam",
};

const isSectionPage = (id: string): id is (typeof SECTION_PAGES)[number] =>
  (SECTION_PAGES as readonly string[]).includes(id);

const isPanelPage = (id: string): id is PanelPage =>
  (PANEL_PAGES as readonly string[]).includes(id);

/**
 * The pages this caller gets, in the order the backend sends them.
 *
 * Staff choose the sections per institution type in the admin, and can adjust
 * them per institution; `/me` serves the result as `sections`. Without it (a
 * backend that predates sections) every section shows, as before. Keys this
 * build does not know yet are skipped, and with none left the summary stays,
 * so the panel always has a page to open. An admin gets Equipo last.
 */
export const institutionPages = (
  sections: readonly string[] | null | undefined,
  role: InstitutionRole,
): PanelPage[] => {
  const known: PanelPage[] = sections
    ? sections.filter(isSectionPage)
    : [...SECTION_PAGES];
  const pages: PanelPage[] = known.length > 0 ? known : ["resumen"];
  return role === "admin" ? [...pages, TEAM_PAGE] : pages;
};

/** The page a hash names, falling back to the summary for anything else. */
export const pageFromHash = (hash: string): PanelPage => {
  const id = hash.replace(/^#/, "");
  return isPanelPage(id) ? id : "resumen";
};
