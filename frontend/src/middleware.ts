import astroFormsMiddleware from "@astro-utils/forms";
import { defineMiddleware, sequence } from "astro/middleware";
import { DEFAULT_LANG, LANG_COOKIE, isLang, resolveLang } from "./i18n/config";

// Resolves the active language for every request and exposes it as
// `Astro.locals.lang`. Priority:
//   1. The `respira-lang` cookie (set by the language selector).
//   2. The browser's Accept-Language header (first visit, before any selection).
//   3. The default language (es).
const localeMiddleware = defineMiddleware((context, next) => {
  const cookieLang = context.cookies.get(LANG_COOKIE)?.value;

  if (isLang(cookieLang)) {
    context.locals.lang = cookieLang;
  } else {
    const acceptLanguage = context.request.headers.get("accept-language");
    const preferred = acceptLanguage?.split(",")[0];
    context.locals.lang = preferred ? resolveLang(preferred) : DEFAULT_LANG;
  }

  return next();
});

// The institutional pages are rendered per session: the dashboard's HTML
// already carries the institution's data. No cache may keep them, shared or
// the browser's own (back/forward cache included), so a logged-out browser has
// nothing private left to go back to (#355). The API sets the same headers on
// its side (backend/backend/private_responses.py).
const privatePagesMiddleware = defineMiddleware(async (context, next) => {
  const response = await next();
  if (!context.url.pathname.startsWith("/institucion")) {
    return response;
  }
  const markPrivate = (headers: Headers) => {
    headers.set("Cache-Control", "private, no-store");
    headers.append("Vary", "Cookie");
  };
  try {
    // In place, so whatever Astro attached to the response (cookies) stays.
    markPrivate(response.headers);
    return response;
  } catch {
    // A response built by `Response.redirect()` has immutable headers.
    const headers = new Headers(response.headers);
    markPrivate(headers);
    return new Response(response.body, {
      status: response.status,
      statusText: response.statusText,
      headers,
    });
  }
});

export const onRequest = sequence(
  localeMiddleware,
  privatePagesMiddleware,
  astroFormsMiddleware(),
);
