import type { GraphData, NodeKind } from "../../contracts/graph";
import type { CameraState } from "sigma/types";
import type { SearchHit } from "../../contracts/search";
import { FILTER_CONFIG, MAP_CONFIG, TAB_LIST_CONFIG } from "../../core/config";
import { groupIdOf, groupsById, nodeLabel } from "../../core/data";
import { kindLabel, t } from "../../core/i18n";
import type { AppState, Store } from "../../core/state";
import { describeRepoEdge, DEFAULT_REPO_SIGNALS } from "../../core/repoEdges";
import { themeById } from "../../core/themes";
import { mapLabel, type SandboxBranch } from "../../map/build";
import { buildDisplaySliders, type DisplaySettings } from "../filterControls";
import { renderNodeSummaryCard, renderPanelList, type NodeDetails } from "../panels";
import { buildSearchIndex, searchHits } from "../search";
import { sandboxCopy } from "./copy";
import { LANES, mountSandboxColumns, type DiagramEdge } from "./diagram";
import { layoutNetwork, type NetworkLayout } from "./layout";
import { mountSandboxNetwork } from "./network";
import { buildSandboxTopology, pathTo, shortestPaths } from "./topology";
import "./sandbox.css";

const LANE_TITLES = { author: "tab.authors", pub: "tab.pubs", repo: "tab.repos" } as const;
const HISTORY_LIMIT = 50;
const SANDBOX_SIGNALS = { ...DEFAULT_REPO_SIGNALS, semantic: true };

interface WorkspaceSnapshot {
  keys: string[];
  roots: string[];
  anchor: string | null;
  active: string | null;
}

type View = "network" | "columns";

function button(label: string, action: () => void): HTMLButtonElement {
  const element = document.createElement("button");
  element.type = "button";
  element.textContent = label;
  element.addEventListener("click", action);
  return element;
}

function textElement<T extends keyof HTMLElementTagNameMap>(
  tag: T,
  label: string,
  className?: string,
): HTMLElementTagNameMap[T] {
  const element = document.createElement(tag);
  element.textContent = label;
  if (className) element.className = className;
  return element;
}

export function mountSandbox(
  dialog: HTMLDialogElement,
  store: Store<AppState>,
  data: GraphData,
  details: NodeDetails,
  requestClose: () => void,
) {
  function element<T extends HTMLElement = HTMLElement>(id: string): T {
    const found = dialog.querySelector<T>(`#${id}`);
    if (!found) throw new Error(`sandbox element missing: ${id}`);
    return found;
  }

  const search = element<HTMLInputElement>("sandbox-query");
  const displaySettings = element("sandbox-display");
  const displaySliders = element("sandbox-display-sliders");
  const results = element("sandbox-results");
  const neighborPages = element("sandbox-neighbor-pages");
  const previousNeighbors = element<HTMLButtonElement>("sandbox-neighbor-prev");
  const nextNeighbors = element<HTMLButtonElement>("sandbox-neighbor-next");
  const neighborPageStatus = element("sandbox-neighbor-page");
  const filters = element("sandbox-types");
  const warning = element("sandbox-warning");
  const inspector = element("sandbox-inspector");
  const diagram = element("sandbox-diagram");
  const empty = element("sandbox-empty");
  const viewport = element("sandbox-viewport");
  const network = element("sandbox-network");
  const columns = element("sandbox-columns-view");
  const status = element("sandbox-status");
  const reset = element<HTMLButtonElement>("sandbox-reset");
  const confirm = element<HTMLDialogElement>("sandbox-confirm");
  const undo = element<HTMLButtonElement>("sandbox-undo");
  const redo = element<HTMLButtonElement>("sandbox-redo");
  const viewButtons = {
    network: element<HTMLButtonElement>("sandbox-view-network"),
    columns: element<HTMLButtonElement>("sandbox-view-columns"),
  };
  const zoomIn = element<HTMLButtonElement>("sandbox-zoom-in");
  const zoomOut = element<HTMLButtonElement>("sandbox-zoom-out");
  const zoomFit = element<HTMLButtonElement>("sandbox-zoom-fit");
  const title = element("sandbox-title");
  const close = element<HTMLButtonElement>("sandbox-close");
  const nodeButtons = new Map<string, HTMLButtonElement>();
  const drawColumns = mountSandboxColumns(
    viewport,
    element<HTMLCanvasElement>("sandbox-edges"),
    nodeButtons,
    () => {
      const colors = themeById(store.get().theme);
      return { edge: colors.ui.muted, accent: colors.ui.accent };
    },
  );

  let picked = new Set<string>();
  let branchRoots = new Set<string>();
  const past: WorkspaceSnapshot[] = [];
  const future: WorkspaceSnapshot[] = [];
  let view: View = "network";
  let graphView: ReturnType<typeof mountSandboxNetwork> | undefined;
  let graphCamera: CameraState | undefined;
  let networkLayout: NetworkLayout | null = null;
  let positionVersion = 0;
  let placedVersion = -1;
  let anchor: string | null = null;
  let active: string | null = null;
  let pending: { key: string; reachable: boolean } | null = null;
  let kind: NodeKind | "all" = "all";
  let topology: ReturnType<typeof buildSandboxTopology> | undefined;
  let index: SearchHit[] = [];
  let indexVersion = "";
  let fromAnchor: Map<string, string | null> | undefined;
  let fromWorkspace: Map<string, string | null> | undefined;
  const display: DisplaySettings = {
    edgeZoomThreshold: MAP_CONFIG.camera.maxRatio,
    labelZoomThreshold: 1,
    nodeSize: 4,
    regionZoomThreshold: FILTER_CONFIG.regionZoom.default,
    regionMinNodes: FILTER_CONFIG.regionMinNodes.default,
  };
  let neighborPage = 0;
  let neighborSource: string | null = null;
  let displayLang: AppState["lang"] | undefined;
  let example: [string, string, string] | null = null;

  const lang = () => store.get().lang;
  const copy = () => sandboxCopy[lang()];
  const graph = () => (topology ??= buildSandboxTopology(data));
  const groups = groupsById(data);
  const lane = (type: NodeKind) => element(`sandbox-${type}`);

  function repoReason(from: string, to: string): string | undefined {
    const edge = graph().repoEdge(from, to);
    if (edge?.via?.length) return describeRepoEdge(edge, lang(), SANDBOX_SIGNALS);
  }

  function label(key: string): string {
    const node = graph().nodes.get(key);
    if (!node) return key;
    return nodeLabel(node, lang(), details.publications);
  }

  function setAnchor(key: string | null): void {
    if (anchor === key) return;
    anchor = key;
    fromAnchor = undefined;
  }

  function snapshot(): WorkspaceSnapshot {
    return { keys: [...picked], roots: [...branchRoots], anchor, active };
  }

  function workspaceChanged(): void {
    positionVersion++;
    networkLayout = null;
    graphCamera = undefined;
    fromWorkspace = undefined;
    pending = null;
  }

  function releaseGraph(keepCamera: boolean): void {
    if (!graphView) return;
    graphCamera = keepCamera ? graphView.getCamera() : undefined;
    graphView.dispose();
    graphView = undefined;
  }

  function remember(): void {
    past.push(snapshot());
    if (past.length > HISTORY_LIMIT) past.shift();
    future.length = 0;
    workspaceChanged();
  }

  function restore(source: WorkspaceSnapshot[], destination: WorkspaceSnapshot[]): void {
    const previous = source.pop();
    if (!previous) return;
    destination.push(snapshot());
    picked = new Set(previous.keys);
    branchRoots = new Set(previous.roots);
    setAnchor(previous.anchor);
    active = previous.active;
    workspaceChanged();
    render();
  }

  function updateSearchIndex(): boolean {
    const version = `${lang()}/${details.authors.size}/${details.publications.size}/${details.repositories.size}`;
    if (version === indexVersion) return false;
    index = buildSearchIndex(
      data,
      lang(),
      details.publications,
      details.repositories,
      details.authors,
    ).filter((hit) => hit.kind !== "dept");
    indexVersion = version;
    return true;
  }

  function focusNode(key: string): void {
    active = key;
    renderWorkspace();
    if (!search.value.trim()) renderResults();
    if (view === "network") {
      graphView?.showNode(key);
      return;
    }
    const target = nodeButtons.get(key);
    target?.focus({ preventScroll: true });
    target?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }

  function add(keys: Iterable<string>, focus?: string, roots: readonly string[] = []): void {
    const additions = [...keys].filter((key) => graph().nodes.has(key) && !picked.has(key));
    const newRoots = roots.filter((key) => graph().nodes.has(key) && !branchRoots.has(key));
    if (additions.length || newRoots.length) {
      remember();
      for (const key of additions) picked.add(key);
      for (const key of newRoots) if (picked.has(key)) branchRoots.add(key);
    }
    setAnchor(anchor ?? picked.values().next().value ?? null);
    active = focus !== undefined && picked.has(focus) ? focus : (active ?? anchor);
    pending = null;
    render();
  }

  function requestAdd(key: string): void {
    if (picked.has(key)) return focusNode(key);
    const candidates = graph().links.get(key);
    if (
      !picked.size ||
      (candidates && Array.from(candidates.keys()).some((id) => picked.has(id)))
    ) {
      add([key], key);
      findResult(key)?.focus();
      return;
    }

    fromWorkspace ??= shortestPaths(graph().links, picked);
    pending = { key, reachable: fromWorkspace.has(key) };
    renderWarning();
    warning.querySelector("button")?.focus();
  }

  function findResult(key: string): HTMLButtonElement | undefined {
    return Array.from(results.querySelectorAll("button")).find((item) => item.dataset.key === key);
  }

  function remove(key: string): void {
    remember();
    picked.delete(key);
    branchRoots.delete(key);
    if (anchor === key) setAnchor(picked.values().next().value ?? null);
    if (active === key) active = anchor;
    pending = null;
    render();
    if (active === null) search.focus();
    else if (view === "columns") nodeButtons.get(active)?.focus();
  }

  function renderWarning(): void {
    warning.hidden = pending === null;
    if (!pending) {
      warning.replaceChildren();
      return;
    }
    const { key, reachable } = pending;
    const c = copy();
    const actions = document.createElement("div");
    actions.className = "sandbox-actions";
    actions.append(
      button(c.addAnyway, () => {
        add([key], key);
        findResult(key)?.focus();
      }),
      button(c.cancel, () => {
        pending = null;
        renderWarning();
        findResult(key)?.focus();
      }),
    );
    warning.replaceChildren(
      textElement("strong", label(key)),
      textElement("p", reachable ? c.warnIndirect : c.warnNone),
      actions,
    );
  }

  function renderResults(): void {
    const c = copy();
    const query = search.value.trim();
    if (neighborSource !== active) {
      neighborSource = active;
      neighborPage = 0;
    }
    neighborPages.hidden = true;
    let hits: { key: string; kind: SearchHit["kind"]; label?: string }[];
    if (!query) {
      if (active === null) {
        results.replaceChildren(textElement("p", c.hint, "sandbox-muted"));
        return;
      }
      const neighbors = graph().links.get(active);
      hits = [];
      for (const key of neighbors?.keys() ?? []) {
        const node = graph().nodes.get(key);
        if (!node || picked.has(key) || (kind !== "all" && kind !== node.kind)) continue;
        hits.push(node);
      }
      if (!hits.length) {
        results.replaceChildren(textElement("p", c.hint, "sandbox-muted"));
        return;
      }
      const { pageSize } = TAB_LIST_CONFIG;
      const pageCount = Math.ceil(hits.length / pageSize);
      neighborPage = Math.min(neighborPage, pageCount - 1);
      previousNeighbors.disabled = neighborPage === 0;
      nextNeighbors.disabled = neighborPage === pageCount - 1;
      neighborPageStatus.textContent = `${neighborPage + 1} / ${pageCount}`;
      neighborPages.hidden = pageCount === 1;
      hits = hits.slice(neighborPage * pageSize, (neighborPage + 1) * pageSize);
    } else {
      hits = searchHits(index, query)
        .filter((hit) => kind === "all" || hit.kind === kind)
        .slice(0, 15);
    }
    if (!hits.length) {
      results.replaceChildren(textElement("p", c.none, "sandbox-muted"));
      return;
    }
    results.replaceChildren(
      ...(query ? [] : [textElement("p", c.suggested, "sandbox-suggestions")]),
      ...hits.map((hit) => {
        const item = button(label(hit.key), () => requestAdd(hit.key));
        item.className = "sandbox-result";
        item.dataset.key = hit.key;
        item.dataset.kind = hit.kind;
        item.title = hit.label ?? item.textContent;
        const reason = !query && active !== null ? repoReason(active, hit.key) : undefined;
        item.append(
          textElement(
            "small",
            picked.has(hit.key) ? c.added : (reason ?? t(`kind.${hit.kind}`, lang())),
            "sandbox-muted",
          ),
        );
        return item;
      }),
    );
  }

  function renderRoute(fromKey: string, current: string, path: string[]): HTMLDivElement {
    const c = copy();
    const route = document.createElement("div");
    route.className = "sandbox-route";
    route.append(textElement("h3", c.distance, "sandbox-section-heading"));

    if (path.length) route.append(textElement("p", c.hops(path.length - 1), "sandbox-hop-count"));

    const steps = document.createElement("ol");
    steps.className = "sandbox-path sandbox-route-path";
    steps.setAttribute("role", "list");
    let previous: string | undefined;
    for (const key of path.length ? path : [fromKey, current]) {
      const step = document.createElement("li");
      if (path.length && previous !== undefined) {
        const transition = document.createElement("div");
        transition.className = "sandbox-route-transition";
        const arrow = textElement("span", "↓");
        arrow.setAttribute("aria-hidden", "true");
        transition.append(arrow);
        const relation = graph().links.get(previous)?.get(key);
        if (relation)
          transition.append(
            textElement("small", repoReason(previous, key) ?? c.relation[relation]),
          );
        step.append(transition);
      }

      const endpoint = key === fromKey ? c.from : key === current ? c.to : null;
      if (endpoint) step.append(textElement("small", endpoint, "sandbox-muted"));
      const name = picked.has(key)
        ? button(label(key), () => focusNode(key))
        : textElement("span", label(key));
      if (endpoint) name.classList.add("sandbox-route-endpoint");
      step.append(name);
      steps.append(step);
      previous = key;
    }
    route.append(steps);

    if (!path.length) {
      route.append(textElement("p", c.noPath, "sandbox-muted"));
    } else {
      const intermediates = path.slice(1, -1).filter((key) => !picked.has(key));
      if (intermediates.length)
        route.append(
          button(c.addPath, () => {
            add(intermediates);
            if (view === "columns") nodeButtons.get(current)?.focus();
          }),
        );
    }

    return route;
  }

  function renderInspector(path: string[]): void {
    const c = copy();
    const current = active;
    const node = current === null ? undefined : graph().nodes.get(current);
    if (!node || current === null) {
      inspector.replaceChildren(textElement("p", c.inspectHint, "sandbox-muted"));
      return;
    }
    const card = renderNodeSummaryCard(node, groups.get(node.dept), lang(), details);
    const children: HTMLElement[] = [card];
    const actions = document.createElement("div");
    actions.className = "sandbox-actions";
    if (anchor !== null && anchor !== current)
      actions.append(
        button(c.setAnchor, () => {
          setAnchor(current);
          focusNode(current);
        }),
      );
    actions.append(button(c.remove, () => remove(current)));
    children.push(actions);
    if (anchor !== null && anchor !== current) children.push(renderRoute(anchor, current, path));
    if (picked.size === 1) {
      inspector.replaceChildren(...children);
      return;
    }
    children.push(textElement("h3", c.direct, "sandbox-section-heading"));

    const direct = [...(graph().links.get(current) ?? [])].filter(([key]) => picked.has(key));
    if (direct.length) {
      children.push(
        renderPanelList(
          {
            kind: "list",
            nodeKind: "mixed",
            items: direct.map(([key, relation]) => ({
              kind: "ref",
              selection: { kind: "node", key },
              nodeKind: graph().nodes.get(key)?.kind,
              label: label(key),
              meta: repoReason(current, key) ?? c.relation[relation],
            })),
          },
          lang(),
          (selection) => {
            if (selection.kind === "node") focusNode(selection.key);
          },
        ),
      );
    } else {
      children.push(textElement("p", c.noDirect, "sandbox-muted"));
    }
    inspector.replaceChildren(...children);
  }

  function renderWorkspace(): void {
    const isNetwork = view === "network";
    diagram.hidden = !picked.size;
    empty.hidden = Boolean(picked.size);
    reset.hidden = !picked.size;
    undo.disabled = !past.length;
    redo.disabled = !future.length;
    network.hidden = !isNetwork;
    columns.hidden = isNetwork;
    diagram.dataset.view = view;
    element("sandbox-lane-headings").hidden = isNetwork;
    element("sandbox-map-controls").hidden = !isNetwork || !picked.size;
    displaySettings.hidden = !isNetwork;
    for (const [key, item] of nodeButtons) {
      if (picked.has(key)) continue;
      item.remove();
      nodeButtons.delete(key);
    }
    for (const key of picked) {
      const node = graph().nodes.get(key);
      if (!node) continue;
      let item = nodeButtons.get(key);
      if (!item) {
        item = button("", () => focusNode(key));
        item.className = "sandbox-node";
        item.dataset.kind = node.kind;
        item.dataset.key = key;
        nodeButtons.set(key, item);
      }
      const name = label(key);
      if (item.title !== name) {
        item.title = name;
        item.setAttribute("aria-label", name);
        item.replaceChildren(textElement("span", name, "sandbox-node-label"));
      }
      if (placedVersion !== positionVersion) {
        lane(node.kind).append(item);
      }
      item.setAttribute("aria-pressed", String(key === active));
      item.toggleAttribute("data-anchor", key === anchor);
    }
    placedVersion = positionVersion;
    const counts = new Map<NodeKind, number>();
    for (const key of picked) {
      const type = graph().nodes.get(key)?.kind;
      if (type) counts.set(type, (counts.get(type) ?? 0) + 1);
    }
    for (const type of LANES) {
      element(`sandbox-head-${type}`).textContent =
        `${t(LANE_TITLES[type], lang())} · ${counts.get(type) ?? 0}`;
    }

    let path: string[] = [];
    if (active !== null && anchor !== null && active !== anchor) {
      fromAnchor ??= shortestPaths(graph().links, [anchor]);
      path = pathTo(fromAnchor, active);
      if (path.some((key) => !picked.has(key))) {
        const visiblePath = pathTo(shortestPaths(graph().links, [anchor], picked), active);
        if (visiblePath.length === path.length) path = visiblePath;
      }
    }
    const nextInPath = new Map(path.slice(0, -1).map((key, i) => [key, path[i + 1]]));
    const edges: DiagramEdge[] = [];
    for (const from of picked) {
      for (const to of graph().links.get(from)?.keys() ?? []) {
        if (from >= to || !picked.has(to)) continue;
        edges.push({
          from,
          to,
          highlighted:
            active === from ||
            active === to ||
            nextInPath.get(from) === to ||
            nextInPath.get(to) === from,
        });
      }
    }
    const c = copy();
    status.textContent = `${picked.size} ${c.nodes} · ${edges.length} ${c.links}`;
    if (isNetwork && picked.size) {
      networkLayout ??= layoutNetwork(picked, graph().links);
      graphView ??= mountSandboxNetwork(
        network,
        data,
        () => themeById(store.get().theme),
        lang,
        focusNode,
        () => display,
      );
      graphView.render(networkLayout, edges, active, anchor, branchRoots, (key) => {
        const node = graph().nodes.get(key);
        if (!node) throw new Error(`sandbox node missing: ${key}`);
        const name = nodeLabel(node, lang(), details.publications);
        return {
          kind: node.kind,
          dept: node.dept,
          label: mapLabel(node.kind, name),
          color: groups.get(groupIdOf(node))?.color ?? MAP_CONFIG.node.fallbackColor,
        };
      });
      if (graphCamera) {
        graphView.restoreCamera(graphCamera);
        graphCamera = undefined;
      }
    } else {
      releaseGraph(Boolean(picked.size));
      if (!isNetwork && picked.size) drawColumns.update(edges);
    }
    renderInspector(path);
  }

  function render(): void {
    const c = copy();
    if (displayLang !== lang()) {
      for (const input of displaySliders.querySelectorAll("input")) {
        input.dispatchEvent(new Event("filter-sync"));
      }
      displayLang = lang();
      displaySliders.replaceChildren(
        ...buildDisplaySliders(
          display,
          displayLang,
          (key, value) => {
            display[key] = value;
            graphView?.refresh();
          },
          MAP_CONFIG.camera.maxRatio,
        ),
      );
    }
    title.textContent = c.title;
    element("sandbox-display-label").textContent = t("filter.displayOptions", lang());
    previousNeighbors.setAttribute("aria-label", t("tab.prevPage", lang()));
    nextNeighbors.setAttribute("aria-label", t("tab.nextPage", lang()));
    close.textContent = c.back;
    reset.textContent = c.reset;
    undo.textContent = c.undo;
    redo.textContent = c.redo;
    element("sandbox-confirm-title").textContent = c.confirmReset;
    element("sandbox-confirm-description").textContent = c.confirmDetail;
    element("sandbox-confirm-cancel").textContent = c.cancel;
    element("sandbox-confirm-clear").textContent = c.reset;
    element("sandbox-views").setAttribute("aria-label", c.view);
    network.setAttribute("aria-label", c.title);
    viewButtons.network.textContent = c.network;
    viewButtons.columns.textContent = c.columns;
    element("sandbox-zoom").setAttribute("aria-label", c.zoom);
    const legend = element("sandbox-map-legend");
    legend.setAttribute("aria-label", c.legend);
    legend.replaceChildren(
      ...LANES.map((nodeKind) => {
        const item = textElement("li", kindLabel(nodeKind, lang()));
        item.dataset.kind = nodeKind;
        return item;
      }),
    );
    zoomIn.setAttribute("aria-label", c.zoomIn);
    zoomOut.setAttribute("aria-label", c.zoomOut);
    zoomFit.textContent = c.fit;
    element("sandbox-search-label").textContent = c.search;
    search.placeholder = c.placeholder;
    element("sandbox-workspace-label").textContent = c.workspace;
    empty.replaceChildren(textElement("h2", c.empty), textElement("p", c.start, "sandbox-muted"));
    if (example) {
      const sample = example;
      empty.append(
        button(c.example, () => {
          add(sample, sample[2]);
          focusNode(sample[2]);
        }),
      );
    }
    filters.replaceChildren(
      ...(["all", ...LANES] as const).map((type) => {
        const filter = button(type === "all" ? c.all : t(`kind.${type}`, lang()), () => {
          if (kind !== type) neighborPage = 0;
          kind = type;
          for (const item of filters.querySelectorAll("button")) {
            item.setAttribute("aria-pressed", String(item.dataset.kind === kind));
          }
          renderResults();
        });
        filter.dataset.kind = type;
        filter.setAttribute("aria-pressed", String(type === kind));
        return filter;
      }),
    );
    renderResults();
    renderWarning();
    renderWorkspace();
  }

  function findExample(): typeof example {
    for (const { s: repository, t: publication } of data.repo_pub_edges ?? []) {
      if (!graph().nodes.has(repository) || !graph().nodes.has(publication)) continue;
      const repoLinks = graph().links.get(repository);
      for (const [author, relation] of graph().links.get(publication) ?? []) {
        if (relation === "authorship" && !repoLinks?.has(author))
          return [author, publication, repository];
      }
    }
    return null;
  }

  close.addEventListener("click", requestClose);
  dialog.addEventListener("cancel", (event) => {
    event.preventDefault();
    requestClose();
  });
  reset.addEventListener("click", () => {
    confirm.returnValue = "";
    confirm.showModal();
  });
  confirm.addEventListener("close", () => {
    if (confirm.returnValue !== "clear") return;
    remember();
    picked.clear();
    branchRoots.clear();
    setAnchor(null);
    active = null;
    example ??= findExample();
    render();
    search.focus();
  });
  undo.addEventListener("click", () => restore(past, future));
  redo.addEventListener("click", () => restore(future, past));
  for (const next of ["network", "columns"] as const) {
    viewButtons[next].addEventListener("click", () => {
      if (view === next) return;
      view = next;
      if (view === "network") drawColumns.clear();
      viewButtons.network.setAttribute("aria-pressed", String(next === "network"));
      viewButtons.columns.setAttribute("aria-pressed", String(next === "columns"));
      renderWorkspace();
    });
  }
  zoomOut.addEventListener("click", () => graphView?.zoom(-1));
  zoomIn.addEventListener("click", () => graphView?.zoom(1));
  zoomFit.addEventListener("click", () => graphView?.zoom("fit"));
  dialog.addEventListener("keydown", (event) => {
    if (event.key === "Escape" || event.key === "/") event.stopPropagation();
    if (event.key === "Enter" && event.target === search) {
      event.preventDefault();
      results.querySelector("button")?.click();
    }
    if (
      !confirm.open &&
      event.target !== search &&
      (event.metaKey || event.ctrlKey) &&
      event.key.toLowerCase() === "z"
    ) {
      event.preventDefault();
      if (event.shiftKey) restore(future, past);
      else restore(past, future);
    }
  });
  search.addEventListener("input", () => {
    neighborPage = 0;
    pending = null;
    renderWarning();
    renderResults();
  });
  previousNeighbors.addEventListener("click", () => {
    neighborPage -= 1;
    renderResults();
  });
  nextNeighbors.addEventListener("click", () => {
    neighborPage += 1;
    renderResults();
  });
  store.subscribe((state) => {
    if (state.screen === "sandbox" && dialog.open && updateSearchIndex()) render();
  });

  return {
    open(branch?: SandboxBranch) {
      updateSearchIndex();
      if (!picked.size) example ??= findExample();
      dialog.showModal();
      if (branch) add(branch.keys, branch.focus, branch.roots);
      else render();
      search.focus();
    },
    close() {
      if (confirm.open) confirm.close();
      dialog.close();
      releaseGraph(true);
      drawColumns.clear();
      pending = null;
      fromAnchor = undefined;
      fromWorkspace = undefined;
      topology = undefined;
      networkLayout = null;
      index = [];
      indexVersion = "";
      for (const input of displaySliders.querySelectorAll("input")) {
        const key = input.dataset.filter as keyof DisplaySettings;
        input.value = String(display[key]);
        input.dispatchEvent(new Event("filter-sync"));
      }
      results.replaceChildren();
      inspector.replaceChildren();
      for (const item of nodeButtons.values()) item.remove();
      nodeButtons.clear();
      placedVersion = -1;
    },
  };
}
