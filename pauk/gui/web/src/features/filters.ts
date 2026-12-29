import { buildFilterRow, buildCheckboxRow } from "./filterControls";
import type { GraphData } from "../contracts/graph";
import { FILTER_CONFIG } from "../core/config";
import { isolatedAuthors, noDeptId } from "../map/build";
import { requireElement } from "../core/dom";
import { t, type Lang } from "../core/i18n";
import type { AppState, Store } from "../core/state";
import { DEFAULT_REPO_SIGNALS, REPO_EDGE_SIGNALS, repoEdgeVisible } from "../core/repoEdges";

type Filters = AppState["filters"];

interface FilterControl {
  key: keyof AppState["filters"];
  row: HTMLElement;
  sync: (filters: Filters) => void;
  dispose(): void;
}

interface FilterRowOptions {
  key: keyof AppState["filters"];
  label: string;
  min: number;
  max: number;
  step?: number;
  value: (filters: Filters) => number;
  /** Debounced: applying a filter rebuilds the whole graph. */
  onChange: (value: number) => void;
}

function rangeControl(options: FilterRowOptions, filters: Filters): FilterControl {
  let applied = options.value(filters);
  const { row, input, dispose } = buildFilterRow({ ...options, value: applied });
  return {
    key: options.key,
    row,
    dispose,
    sync(nextFilters) {
      const next = options.value(nextFilters);
      if (next === applied) return;
      applied = next;
      input.max = String(Math.max(Number(input.max), next));
      input.value = String(next);
      input.dispatchEvent(new Event("filter-sync"));
    },
  };
}

interface CheckboxRowOptions {
  key: keyof AppState["filters"];
  label: string;
  hint?: string;
  checked: (filters: Filters) => boolean;
  onChange: (checked: boolean) => void;
}

function checkboxControl(options: CheckboxRowOptions, filters: Filters): FilterControl {
  const { row, input, dispose } = buildCheckboxRow({
    ...options,
    checked: options.checked(filters),
  });
  return {
    key: options.key,
    row,
    dispose,
    sync(nextFilters) {
      input.checked = options.checked(nextFilters);
    },
  };
}

const ADVANCED_FILTER_KEYS = new Set<keyof AppState["filters"]>([
  "nodeSize",
  "edgeZoomThreshold",
  "labelZoomThreshold",
  "regionZoomThreshold",
  "regionMinNodes",
]);

/**
 * Rebuilds the rows only on tab, language or screen change, discarding pending
 * edits. Other updates synchronize existing controls without interrupting other
 * fields.
 *
 * @returns Unmount function.
 */
export function mountFilters(store: Store<AppState>): () => void {
  const container = requireElement("filter-bar");
  const sectionLabel = requireElement("filters-section-label");

  let prevTab: AppState["tab"] | null = null;
  let prevLang: Lang | null = null;
  let prevScreen: AppState["screen"] | null = null;
  let controls: FilterControl[] = [];

  function setFilter(patch: Partial<AppState["filters"]>): void {
    store.set({ filters: { ...store.get().filters, ...patch } });
  }

  function render(state: AppState): void {
    if (state.tab === prevTab && state.lang === prevLang && state.screen === prevScreen) {
      controls.forEach((control) => control.sync(state.filters));
      return;
    }
    controls.forEach((control) => control.dispose());
    prevTab = state.tab;
    prevLang = state.lang;
    prevScreen = state.screen;

    const { lang, filters } = state;
    const rangeRow = (options: FilterRowOptions) => rangeControl(options, filters);
    const checkboxRow = (options: CheckboxRowOptions) => checkboxControl(options, filters);
    sectionLabel.textContent = t("section.filters", lang);
    const rows: FilterControl[] = [
      rangeRow({
        key: "edgeZoomThreshold",
        label: t("filter.edgeZoom", lang),
        min: FILTER_CONFIG.edgeZoom.min,
        max: FILTER_CONFIG.edgeZoom.max,
        step: FILTER_CONFIG.edgeZoom.step,
        value: (f) => f.edgeZoomThreshold,
        onChange: (value) => setFilter({ edgeZoomThreshold: value }),
      }),
      rangeRow({
        key: "labelZoomThreshold",
        label: t("filter.labelZoom", lang),
        min: FILTER_CONFIG.labelZoom.min,
        max: FILTER_CONFIG.labelZoom.max,
        step: FILTER_CONFIG.labelZoom.step,
        value: (f) => f.labelZoomThreshold ?? FILTER_CONFIG.labelZoom.default,
        onChange: (value) => setFilter({ labelZoomThreshold: value }),
      }),
      rangeRow({
        key: "nodeSize",
        label: t("filter.nodeSize", lang),
        ...FILTER_CONFIG.nodeSize,
        value: (f) => f.nodeSize ?? FILTER_CONFIG.nodeSize.default,
        onChange: (value) => setFilter({ nodeSize: value }),
      }),
    ];

    if (state.tab === 1) {
      rows.push(
        rangeRow({
          key: "minCoauth",
          label: t("filter.coauth", lang),
          min: FILTER_CONFIG.coauth.min,
          max: FILTER_CONFIG.coauth.max,
          value: (f) => f.minCoauth,
          onChange: (value) => setFilter({ minCoauth: value }),
        }),
        checkboxRow({
          key: "showNoDeptAuthors",
          label: t("filter.showNoDept", lang),
          checked: (f) => f.showNoDeptAuthors,
          onChange: (checked) => setFilter({ showNoDeptAuthors: checked }),
        }),
        checkboxRow({
          key: "showExternalAuthors",
          label: t("filter.showExternal", lang),
          checked: (f) => f.showExternalAuthors,
          onChange: (checked) => setFilter({ showExternalAuthors: checked }),
        }),
        checkboxRow({
          key: "showIsolatedAuthors",
          label: t("filter.showIsolated", lang),
          hint: t("filter.showIsolatedHint", lang),
          checked: (f) => f.showIsolatedAuthors,
          onChange: (checked) => setFilter({ showIsolatedAuthors: checked }),
        }),
      );
    } else if (state.tab === 2) {
      for (const reason of REPO_EDGE_SIGNALS) {
        rows.push(
          checkboxRow({
            key: "repoSignals",
            label: t(`filter.repo.${reason}`, lang),
            hint: reason === "semantic" ? t("filter.repoHint", lang) : undefined,
            checked: (f) => (f.repoSignals ?? DEFAULT_REPO_SIGNALS)[reason],
            onChange: (checked) =>
              setFilter({
                repoSignals: {
                  ...(store.get().filters.repoSignals ?? DEFAULT_REPO_SIGNALS),
                  [reason]: checked,
                },
              }),
          }),
        );
      }
    } else if (state.tab === 3) {
      rows.push(
        rangeRow({
          key: "minSharedAuthors",
          label: t("filter.sharedAuthors", lang),
          min: FILTER_CONFIG.sharedAuthors.min,
          max: FILTER_CONFIG.sharedAuthors.max,
          value: (f) => f.minSharedAuthors,
          onChange: (value) => setFilter({ minSharedAuthors: value }),
        }),
        rangeRow({
          key: "yearMax",
          label: t("filter.yearMax", lang),
          min: FILTER_CONFIG.year.min,
          max: FILTER_CONFIG.year.max,
          value: (f) => f.yearMax,
          onChange: (value) => setFilter({ yearMax: value }),
        }),
        checkboxRow({
          key: "showNoDeptPubs",
          label: t("filter.showNoDept", lang),
          checked: (f) => f.showNoDeptPubs,
          onChange: (checked) => setFilter({ showNoDeptPubs: checked }),
        }),
      );
    }

    rows.push(
      checkboxRow({
        key: "showRegions",
        label: t("filter.showRegions", lang),
        checked: (f) => f.showRegions[state.tab],
        onChange: (checked) =>
          setFilter({ showRegions: { ...store.get().filters.showRegions, [state.tab]: checked } }),
      }),
      rangeRow({
        key: "regionZoomThreshold",
        label: t("filter.regionZoom", lang),
        min: FILTER_CONFIG.regionZoom.min,
        max: FILTER_CONFIG.regionZoom.max,
        step: FILTER_CONFIG.regionZoom.step,
        value: (f) => f.regionZoomThreshold,
        onChange: (value) => setFilter({ regionZoomThreshold: value }),
      }),
      rangeRow({
        key: "regionMinNodes",
        label: t("filter.regionMinNodes", lang),
        min: FILTER_CONFIG.regionMinNodes.min,
        max: FILTER_CONFIG.regionMinNodes.max,
        value: (f) => f.regionMinNodes,
        onChange: (value) => setFilter({ regionMinNodes: value }),
      }),
    );

    controls = rows;
    container.hidden = false;
    const advanced = document.createElement("details");
    advanced.className = "filter-settings";
    const summary = document.createElement("summary");
    summary.textContent = t("filter.displayOptions", lang);
    advanced.append(summary);
    const basic: HTMLElement[] = [];
    for (const control of controls) {
      if (ADVANCED_FILTER_KEYS.has(control.key)) {
        advanced.append(control.row);
      } else {
        basic.push(control.row);
      }
    }
    container.replaceChildren(...basic, advanced);
  }

  render(store.get());
  const unsubscribe = store.subscribe(render);
  return () => {
    unsubscribe();
    controls.forEach((control) => control.dispose());
  };
}

/**
 * Reveals a selected author, publication or repository edge on
 * selection/navigation transitions, not on explicit filter changes. Must
 * subscribe before map/build.ts::mountReactiveGraph, which drops selections
 * missing from the graph.
 */
export function mountHiddenAuthorReveal(store: Store<AppState>, data: GraphData): () => void {
  const authors = new Map(data.authors.map((node) => [node.key, node]));
  const pubs = new Map(data.pubs.map((node) => [node.key, node]));
  const excludedDept = noDeptId(data);
  let prev = store.get();
  return store.subscribe((state) => {
    const navigated =
      state.selection !== prev.selection || state.tab !== prev.tab || state.screen !== prev.screen;
    prev = state;
    const { selection, filters } = state;
    if (!navigated || state.screen !== "app") return;
    const notice = document.getElementById("filter-notice");
    if (notice) notice.hidden = true;
    if (state.tab === 2 && selection?.kind === "edge") {
      // Shared links contain the endpoints, but not the sender's filter settings.
      const edge = data.repo_edges.find((e) => e.s === selection.s && e.t === selection.t);
      const signals = filters.repoSignals ?? DEFAULT_REPO_SIGNALS;
      const reason = edge?.via?.[0];
      if (edge && reason && !repoEdgeVisible(edge, signals)) {
        store.set({ filters: { ...filters, repoSignals: { ...signals, [reason]: true } } });
        if (notice) {
          notice.textContent = `${t("filter.revealed", state.lang)} ${t(`filter.repo.${reason}`, state.lang)}`;
          notice.hidden = false;
        }
      }
      return;
    }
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
