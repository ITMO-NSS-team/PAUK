import type { GraphData } from "../contracts/graph";
import { FILTER_CONFIG } from "../core/config";
import { isolatedAuthors, noDeptId } from "../map/build";
import { requireElement } from "../core/dom";
import { t, type Lang } from "../core/i18n";
import type { AppState, Store } from "../core/state";

import { buildCheckboxRow, buildDisplaySliders, buildFilterRow } from "./filterControls";

export function mountFilters(store: Store<AppState>): () => void {
  const container = requireElement("filter-bar");
  const sectionLabel = requireElement("filters-section-label");

  let prevTab: AppState["tab"] | null = null;
  let prevLang: Lang | null = null;
  let prevScreen: AppState["screen"] | null = null;

  function setFilter(patch: Partial<AppState["filters"]>): void {
    store.set({ filters: { ...store.get().filters, ...patch } });
  }

  function render(state: AppState): void {
    if (state.screen !== "app") {
      if (prevScreen === "app") {
        for (const slider of container.querySelectorAll('input[type="range"]')) {
          slider.dispatchEvent(new Event("filter-sync"));
        }
      }
      prevScreen = state.screen;
      return;
    }
    if (state.tab === prevTab && state.lang === prevLang && state.screen === prevScreen) {
      for (const input of container.querySelectorAll<HTMLInputElement>("input[data-filter]")) {
        const key = input.dataset.filter as keyof AppState["filters"];
        const next =
          key === "showRegions"
            ? state.filters.showRegions[state.tab]
            : key === "labelZoomThreshold"
              ? (state.filters.labelZoomThreshold ?? FILTER_CONFIG.labelZoom.default)
              : key === "nodeSize"
                ? (state.filters.nodeSize ?? FILTER_CONFIG.nodeSize.default)
                : state.filters[key];
        if (input.dataset.syncedValue === String(next)) continue;
        input.dataset.syncedValue = String(next);
        if (input.type === "checkbox") input.checked = Boolean(next);
        else {
          input.max = String(Math.max(Number(input.max), Number(next)));
          input.value = String(next);
          input.dispatchEvent(new Event("filter-sync"));
        }
      }
      return;
    }
    prevTab = state.tab;
    prevLang = state.lang;
    prevScreen = state.screen;

    const { lang, filters } = state;
    sectionLabel.textContent = t("section.filters", lang);
    const rows: HTMLElement[] = [];

    if (state.tab === 1) {
      rows.push(
        buildFilterRow({
          label: t("filter.coauth", lang),
          min: FILTER_CONFIG.coauth.min,
          max: FILTER_CONFIG.coauth.max,
          key: "minCoauth",
          value: filters.minCoauth,
          onChange: (value) => setFilter({ minCoauth: value }),
        }),
        buildCheckboxRow({
          label: t("filter.showNoDept", lang),
          key: "showNoDeptAuthors",
          checked: filters.showNoDeptAuthors,
          onChange: (checked) => setFilter({ showNoDeptAuthors: checked }),
        }),
        buildCheckboxRow({
          label: t("filter.showExternal", lang),
          key: "showExternalAuthors",
          checked: filters.showExternalAuthors,
          onChange: (checked) => setFilter({ showExternalAuthors: checked }),
        }),
        buildCheckboxRow({
          label: t("filter.showIsolated", lang),
          hint: t("filter.showIsolatedHint", lang),
          key: "showIsolatedAuthors",
          checked: filters.showIsolatedAuthors,
          onChange: (checked) => setFilter({ showIsolatedAuthors: checked }),
        }),
      );
    } else if (state.tab === 3) {
      rows.push(
        buildFilterRow({
          label: t("filter.sharedAuthors", lang),
          min: FILTER_CONFIG.sharedAuthors.min,
          max: FILTER_CONFIG.sharedAuthors.max,
          key: "minSharedAuthors",
          value: filters.minSharedAuthors,
          onChange: (value) => setFilter({ minSharedAuthors: value }),
        }),
        buildFilterRow({
          label: t("filter.yearMax", lang),
          min: FILTER_CONFIG.year.min,
          max: FILTER_CONFIG.year.max,
          key: "yearMax",
          value: filters.yearMax,
          onChange: (value) => setFilter({ yearMax: value }),
        }),
        buildCheckboxRow({
          label: t("filter.showNoDept", lang),
          key: "showNoDeptPubs",
          checked: filters.showNoDeptPubs,
          onChange: (checked) => setFilter({ showNoDeptPubs: checked }),
        }),
      );
    }

    rows.push(
      buildCheckboxRow({
        label: t("filter.showRegions", lang),
        key: "showRegions",
        checked: filters.showRegions[state.tab],
        onChange: (checked) =>
          setFilter({ showRegions: { ...store.get().filters.showRegions, [state.tab]: checked } }),
      }),
    );

    container.hidden = false;
    const advanced = document.createElement("details");
    advanced.className = "filter-settings";
    const summary = document.createElement("summary");
    summary.textContent = t("filter.displayOptions", lang);
    advanced.append(summary, ...buildDisplaySliders(
      {
        ...filters,
        nodeSize: filters.nodeSize ?? FILTER_CONFIG.nodeSize.default,
        labelZoomThreshold: filters.labelZoomThreshold ?? FILTER_CONFIG.labelZoom.default,
      },
      lang,
      (key, value) => setFilter({ [key]: value }),
    ));
    for (const slider of container.querySelectorAll('input[type="range"]')) {
      slider.dispatchEvent(new Event("filter-sync"));
    }
    container.replaceChildren(...rows, advanced);
  }

  render(store.get());
  return store.subscribe(render);
}

/**
 * Reveals a selected author/publication hidden by node filters,
 * e.g. after a global search or a link from another card. Must subscribe before
 * map/build.ts::mountReactiveGraph, which drops selections missing from the graph.
 */
export function mountHiddenAuthorReveal(store: Store<AppState>, data: GraphData): () => void {
  const authors = new Map(data.authors.map((node) => [node.key, node]));
  const pubs = new Map(data.pubs.map((node) => [node.key, node]));
  const excludedDept = noDeptId(data);
  let previousSelection = store.get().selection;
  return store.subscribe((state) => {
    const { selection, filters } = state;
    if (state.screen !== "app" || selection === previousSelection) return;
    previousSelection = selection;
    const notice = document.getElementById("filter-notice");
    if (notice) notice.hidden = true;
    if (selection?.kind !== "node") return;
    const author = authors.get(selection.key);
    const pub = pubs.get(selection.key);
    const patch: Partial<AppState["filters"]> = {};
    if (author) {
      if (author.is_itmo === false && !filters.showExternalAuthors)
        patch.showExternalAuthors = true;
      if (
        !filters.showIsolatedAuthors &&
        isolatedAuthors(data, filters.showExternalAuthors || !!patch.showExternalAuthors).has(
          author.key,
        )
      )
        patch.showIsolatedAuthors = true;
      if (author.dept === excludedDept && !filters.showNoDeptAuthors)
        patch.showNoDeptAuthors = true;
    }
    if (pub) {
      if (pub.year !== null && pub.year > filters.yearMax) patch.yearMax = pub.year;
      if (pub.dept === excludedDept && !filters.showNoDeptPubs) patch.showNoDeptPubs = true;
    }
    if (Object.keys(patch).length > 0) {
      store.set({ filters: { ...filters, ...patch } });
      if (notice) {
        const changed = [];
        if (patch.showExternalAuthors) changed.push(t("filter.showExternal", state.lang));
        if (patch.showIsolatedAuthors) changed.push(t("filter.showIsolated", state.lang));
        if (patch.showNoDeptAuthors || patch.showNoDeptPubs)
          changed.push(t("filter.showNoDept", state.lang));
        if (patch.yearMax) changed.push(`${t("filter.yearMax", state.lang)}: ${patch.yearMax}`);
        notice.textContent = `${t("filter.revealed", state.lang)} ${changed.join(", ")}`;
        notice.hidden = false;
      }
    }
  });
}
