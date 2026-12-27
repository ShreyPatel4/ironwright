import { useCallback, useEffect, useState } from "react";

/* Which screen this is, written in the address after the #. So Back, Forward, reload and
   links work, under any path, and the server never sees it (a workspace name stays out of
   its logs). One address per screen:

     #w/<workspace>/<view>   a view of a workspace
     #workspaces             the list
     #settings/<tab>         your org's settings
     #setup/<step>           the setup wizard
     #<view>                 that view of the workspace you had open last
     #invite=, #reset=, #verify=   mailed links. Once used, the token is taken out of the address.

   Anything else counts as no address, and the console picks the screen. */

const LINKS = new Set(["invite", "reset", "verify"]);

function decoded(text) {
  try { return decodeURIComponent(text); } catch { return null; }
}

export function parse(hash, views) {
  const text = hash.replace(/^#/, "");
  const eq = text.indexOf("=");
  if (eq > 0 && LINKS.has(text.slice(0, eq))) {
    // A token that does not decode still reaches the server, which says the link is bad.
    const raw = text.slice(eq + 1);
    return raw ? { at: text.slice(0, eq), token: decoded(raw) ?? raw } : { at: null };
  }
  const [first, second, third] = text.split("/").map(decoded);
  if (first === "w" && second) return { at: "ws", ws: second, view: views.includes(third) ? third : null };
  if (first === "workspaces") return { at: "workspaces" };
  if (first === "settings" || first === "setup") return { at: first, tab: second || null };
  if (views.includes(first)) return { at: "short", view: first };
  return { at: null };
}

export function format(route) {
  if (route.at === "ws") return `#w/${encodeURIComponent(route.ws)}${route.view ? `/${route.view}` : ""}`;
  if (route.at === "short") return `#${route.view}`;
  if (!route.at) return "";
  return `#${route.at}${route.tab ? `/${route.tab}` : ""}`;
}

/* The route, and go(route) to change it. A click adds a step to the history. With
   { replace: true } the address changes and Back does not stop there. */
export function useRoute(views) {
  const [route, setRoute] = useState(() => parse(location.hash, views));

  useEffect(() => {
    // Back and Forward, and a link opened in a tab that already shows the console.
    const read = () => setRoute(parse(location.hash, views));
    window.addEventListener("popstate", read);
    window.addEventListener("hashchange", read);
    return () => {
      window.removeEventListener("popstate", read);
      window.removeEventListener("hashchange", read);
    };
  }, [views]);

  const go = useCallback((next, { replace = false } = {}) => {
    const hash = format(next);
    // The path is written out. A bare "#x" would resolve against <base href>, which is
    // not the page's own address behind coconutlabs.org.
    const url = location.pathname + location.search + hash;
    if (replace) history.replaceState(null, "", url);
    else if (hash !== location.hash) history.pushState(null, "", url);
    setRoute(next);
  }, []);

  return [route, go];
}
