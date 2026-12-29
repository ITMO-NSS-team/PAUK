import type Graph from "graphology";
import type Sigma from "sigma";
import type { EdgeDisplayData, NodeDisplayData } from "sigma/types";
import type { AuthorNode, Edge, GraphData, PubDetail, PubNode, RepoNode } from "../contracts/graph";
import { FILTER_CONFIG, MAP_CONFIG, NO_DEPT_COLOR } from "../core/config";
import {
  buildPublicationEdgeIndex,
  grantIndex,
  groupIdOf,
  groupsById,
  nodeLabel,
} from "../core/data";
import { localize, type Lang } from "../core/i18n";
import { themeById } from "../core/themes";
import { describeRepoEdge, isSemanticOnly, repoEdgeVisible } from "../core/repoEdges";
import { isRegionMode, type AppState, type Selection, type Store, type TabId } from "../core/state";
import type { LabelNode } from "./labels";

type GraphNode = AuthorNode | RepoNode | PubNode;
type Filters = AppState["filters"];
type PubDetailsByKey = Map<string, PubDetail>;

const DEPT_NODE_PREFIX = "dept:";

export function deptNodeKey(deptId: number): string {
  return `${DEPT_NODE_PREFIX}${deptId}`;
}

export function parseDeptNodeKey(key: string): number | null {
  if (!key.startsWith(DEPT_NODE_PREFIX)) return null;
  const id = Number(key.slice(DEPT_NODE_PREFIX.length));
  return Number.isNaN(id) ? null : id;
}

export function mapLabel(kind: GraphNode["kind"], label: string): string {
  const maxLength = MAP_CONFIG.node.labelMaxLength;
  if (kind === "author") return label;
  return label.length > maxLength ? `${label.slice(0, maxLength - 1)}…` : label;
}

/**
 * Found by color, not by the localized name. `null` when absent (e.g. test
 * fixtures): the "no department" filter then hides nothing.
 */
export function noDeptId(data: GraphData): number | null {
  return data.departments.find((dept) => dept.color === NO_DEPT_COLOR)?.id ?? null;
}

const isolatedByData = new WeakMap<GraphData, Map<boolean, Set<string>>>();

/**
 * At most one pub, no co-authors and no repos. External co-authors count only
 * when `withExternal` is set.
 */
export function isolatedAuthors(data: GraphData, withExternal: boolean): Set<string> {
  const byMode = isolatedByData.get(data) ?? new Map<boolean, Set<string>>();
  isolatedByData.set(data, byMode);
  const cached = byMode.get(withExternal);
  if (cached) return cached;

  const counted = new Set(
    data.authors.filter((a) => withExternal || a.is_itmo !== false).map((a) => a.key),
  );
  const withRepo = new Set(data.repo_author_edges.map((edge) => edge.t));
  const pubAuthors = new Map<string, string[]>();
  for (const { s, t } of data.all_edges) {
    if (counted.has(s)) pubAuthors.set(t, [...(pubAuthors.get(t) ?? []), s]);
  }
  const withCoauthor = new Set<string>();
  for (const authors of pubAuthors.values()) {
    if (authors.length > 1) authors.forEach((key) => withCoauthor.add(key));
  }

  const isolated = new Set(
    data.authors
      .filter(
        (a) =>
          counted.has(a.key) &&
          a.pubs_count <= 1 &&
          !withRepo.has(a.key) &&
          !withCoauthor.has(a.key),
      )
      .map((a) => a.key),
  );
  byMode.set(withExternal, isolated);
  return isolated;
}

export function isAuthorShown(data: GraphData, author: AuthorNode, filters: Filters): boolean {
  if (author.is_itmo === false && !filters.showExternalAuthors) return false;
  return (
    filters.showIsolatedAuthors ||
    !isolatedAuthors(data, filters.showExternalAuthors).has(author.key)
  );
}

export function isNodeShown(
  data: GraphData,
  node: GraphNode,
  filters: Filters,
  excludedDept = noDeptId(data),
): boolean {
  if (node.kind === "author") {
    return (
      isAuthorShown(data, node, filters) &&
      (filters.showNoDeptAuthors || node.dept !== excludedDept)
    );
  }
  if (node.kind === "pub") {
    return (
      (node.year === null || node.year <= filters.yearMax) &&
      (filters.showNoDeptPubs || node.dept !== excludedDept)
    );
  }
  return true;
}

const NODE_FILTERS = [
  "yearMax",
  "showNoDeptAuthors",
  "showNoDeptPubs",
  "showExternalAuthors",
  "showIsolatedAuthors",
] as const;

export function nodeFiltersChanged(previous: Filters, next: Filters): boolean {
  return NODE_FILTERS.some((key) => previous[key] !== next[key]);
}

export function tabGraphNodes(data: GraphData, tab: TabId, filters: Filters): GraphNode[] {
  const nodes = tab === 1 ? data.authors : tab === 2 ? data.repos : data.pubs;
  const excludedDept = noDeptId(data);
  return nodes.filter((node) => isNodeShown(data, node, filters, excludedDept));
}

function tabGraphEdges(data: GraphData, tab: TabId, filters: Filters): Edge[] {
  switch (tab) {
    case 1:
      return data.coauth_edges.filter((edge) => edge.w >= filters.minCoauth);
    case 2:
      return data.repo_edges.filter((edge) => repoEdgeVisible(edge, filters.repoSignals));
    case 3:
      return [...buildPublicationEdgeIndex(data).values()].filter(
        (edge) =>
          edge.versionEdges.length > 0 ||
          (edge.hasSharedAuthors && edge.w >= filters.minSharedAuthors),
      );
  }
}

export function populateGraph(
  graph: Graph,
  data: GraphData,
  lang: Lang,
  tab: TabId,
  filters: Filters,
  pubDetails: PubDetailsByKey,
): void {
  graph.clear();

  const groups = groupsById(data);

  const nodes = tabGraphNodes(data, tab, filters);
  for (const node of nodes) {
    graph.addNode(node.key, {
      x: node.gx,
      y: node.gy,
      dept: groupIdOf(node),
      size: MAP_CONFIG.node.radius,
      color: groups.get(groupIdOf(node))?.color ?? MAP_CONFIG.node.fallbackColor,
      label: mapLabel(node.kind, nodeLabel(node, lang, pubDetails)),
    });
  }

  for (const edge of tabGraphEdges(data, tab, filters)) {
    if (!graph.hasNode(edge.s) || !graph.hasNode(edge.t)) continue;
    // mergeEdge: addEdge throws on a repeated pair.
    graph.mergeEdge(edge.s, edge.t, {
      size: MAP_CONFIG.edge.width,
      weight: edge.w,
      via: edge.via,
      semantic_score: edge.semantic_score,
      type: tab === 2 ? (isSemanticOnly(edge) ? "semantic" : "repo") : "line",
    });
  }

  addDeptLabelAnchors(graph, groups, nodes, data.dept_edges, lang);
}

/**
 * One invisible anchor per department present in the tab, at the centroid of
 * its nodes in this tab's layout. Department edges are added hidden, only so
 * `areNeighbors()` works for department selection.
 */
function addDeptLabelAnchors(
  graph: Graph,
  deptById: ReturnType<typeof groupsById>,
  visibleNodes: GraphNode[],
  deptEdges: GraphData["dept_edges"],
  lang: Lang,
): void {
  const nodesByDept = new Map<number, GraphNode[]>();
  for (const node of visibleNodes) {
    const list = nodesByDept.get(groupIdOf(node)) ?? [];
    list.push(node);
    nodesByDept.set(groupIdOf(node), list);
  }

  for (const [deptId, nodes] of nodesByDept) {
    const dept = deptById.get(deptId);
    if (!dept) continue;

    const cx = nodes.reduce((sum, node) => sum + node.gx, 0) / nodes.length;
    const cy = nodes.reduce((sum, node) => sum + node.gy, 0) / nodes.length;

    graph.addNode(deptNodeKey(deptId), {
      x: cx,
      y: cy,
      size: 0,
      color: dept.color,
      label: localize(dept.name, dept.name_en, lang),
    });
  }

  for (const edge of deptEdges) {
    if (!graph.hasNode(deptNodeKey(edge.s)) || !graph.hasNode(deptNodeKey(edge.t))) continue;
    graph.mergeEdge(deptNodeKey(edge.s), deptNodeKey(edge.t), {
      size: MAP_CONFIG.edge.width,
      weight: edge.w,
    });
  }
}

function applyGraphStyling(
  renderer: Sigma,
  store: Store<AppState>,
  pubDetails: PubDetailsByKey,
  proximitySize: (key: string) => number | undefined,
  roots: Set<string>,
  neighborhood: Set<string>,
  hideUnrelated: () => boolean,
): {
  setHoveredNode: (key: string | null, refresh?: boolean) => void;
  setCameraRatio: (ratio: number) => void;
} {
  const graph = renderer.getGraph();
  let hoveredNode: string | null = null;
  let cameraRatio = 1;

  function selectionFocusKey(): string | null {
    const selection = store.get().selection;
    return selection?.kind === "node" ? selection.key : null;
  }

  function selectedDept(): number | null {
    const selection = store.get().selection;
    return selection?.kind === "dept" ? selection.id : null;
  }

  function inSelectedDept(nodeKey: string): boolean {
    const dept = selectedDept();
    return (
      dept !== null && graph.hasNode(nodeKey) && graph.getNodeAttribute(nodeKey, "dept") === dept
    );
  }

  function inSelectedGrant(nodeKey: string): boolean {
    const selection = store.get().selection;
    return (
      selection?.kind === "grant" &&
      (grantIndex(pubDetails).get(selection.key)?.pubs.includes(nodeKey) ?? false)
    );
  }

  function selectionEdgeEndpoints(): [string, string] | null {
    const selection = store.get().selection;
    return selection?.kind === "edge" ? [selection.s, selection.t] : null;
  }

  /** `areNeighbors()` throws on a missing node, so check existence first. */
  function isNeighborOf(focus: string | null, nodeKey: string): boolean {
    return (
      focus !== null &&
      focus !== nodeKey &&
      graph.hasNode(focus) &&
      graph.areNeighbors(focus, nodeKey)
    );
  }

  function outsideSelection(nodeKey: string): boolean {
    if (!hideUnrelated()) return false;
    const selected = selectionFocusKey();
    return (
      selected !== null &&
      selected !== nodeKey &&
      !neighborhood.has(nodeKey) &&
      !isNeighborOf(selected, nodeKey)
    );
  }

  renderer.setSetting("nodeReducer", (nodeKey, data) => {
    if (parseDeptNodeKey(nodeKey) !== null || outsideSelection(nodeKey)) {
      return { ...data, hidden: true, label: "", forceLabel: false, highlighted: false };
    }
    const res: Partial<NodeDisplayData> & Pick<LabelNode, "keepLabel"> = { ...data };
    const selection = store.get().selection;
    const isSelected = selection?.kind === "node" && selection.key === nodeKey;
    const edgeEndpoints = selectionEdgeEndpoints();
    const isSelectedEdgeEndpoint = edgeEndpoints !== null && edgeEndpoints.includes(nodeKey);
    const keepLabel = isSelected || roots.has(nodeKey) || isSelectedEdgeEndpoint;

    if (isSelected) {
      res.highlighted = true;
      res.size = MAP_CONFIG.node.radiusSelected;
    }

    if (roots.has(nodeKey)) res.size = MAP_CONFIG.node.radiusSelected;
    else if (!isSelected) res.size = proximitySize(nodeKey) ?? data.size;

    const selKey = selectionFocusKey();
    const isNeighborOfSelection = neighborhood.has(nodeKey) || isNeighborOf(selKey, nodeKey);
    const isHoveredNode = hoveredNode !== null && hoveredNode === nodeKey;
    const isNeighborOfHover = isNeighborOf(hoveredNode, nodeKey);
    const isNeighborOfEdgeSelection =
      edgeEndpoints !== null &&
      (isNeighborOf(edgeEndpoints[0], nodeKey) || isNeighborOf(edgeEndpoints[1], nodeKey));
    const anyFocusActive =
      roots.size > 0 ||
      selKey !== null ||
      hoveredNode !== null ||
      selection?.kind === "edge" ||
      selection?.kind === "dept" ||
      selection?.kind === "grant";

    if (!keepLabel && anyFocusActive) {
      if (
        isNeighborOfSelection ||
        isHoveredNode ||
        isNeighborOfHover ||
        isNeighborOfEdgeSelection ||
        inSelectedDept(nodeKey) ||
        inSelectedGrant(nodeKey)
      ) {
        // No forced labels for hover neighbours: too noisy while moving the mouse.
        if (isNeighborOfSelection || inSelectedGrant(nodeKey)) res.forceLabel = true;
      } else {
        res.color = themeById(store.get().theme).map.dimNode;
        res.label = "";
      }
    }

    if (keepLabel) {
      res.forceLabel = true;
      res.keepLabel = true;
    } else if (selKey !== null && !isNeighborOfSelection) {
      res.label = "";
    }
    res.size =
      (res.size ?? data.size) *
      ((store.get().filters.nodeSize ?? FILTER_CONFIG.nodeSize.default) / MAP_CONFIG.node.radius);
    return res;
  });

  renderer.setSetting("edgeReducer", (edgeKey, data): Partial<EdgeDisplayData> => {
    const [s, t] = graph.extremities(edgeKey);
    if (parseDeptNodeKey(s) !== null || outsideSelection(s) || outsideSelection(t)) {
      return { ...data, hidden: true };
    }

    const selection = store.get().selection;
    const isSelectedEdge =
      selection?.kind === "edge" &&
      ((s === selection.s && t === selection.t) || (s === selection.t && t === selection.s));

    const selKey = selectionFocusKey();
    const touchesSelection = roots.has(s) || roots.has(t) || s === selKey || t === selKey;
    const beyondThreshold = cameraRatio > store.get().filters.edgeZoomThreshold;
    if (beyondThreshold && !touchesSelection) return { ...data, hidden: true };
    if (isSelectedEdge || beyondThreshold) {
      const showReason = isSelectedEdge && store.get().tab === 2;
      return {
        ...data,
        label: showReason
          ? describeRepoEdge(
              { s, t, w: data.weight, via: data.via, semantic_score: data.semantic_score },
              store.get().lang,
              store.get().filters.repoSignals,
            )
          : "",
        forceLabel: showReason,
        color: themeById(store.get().theme).map.edgeSelected,
        size: MAP_CONFIG.edge.widthSelected,
      };
    }

    const edgeEndpoints = selectionEdgeEndpoints();
    const touchesEdgeSelectionEndpoint =
      edgeEndpoints !== null && (edgeEndpoints.includes(s) || edgeEndpoints.includes(t));
    const touchesHover = hoveredNode !== null && (s === hoveredNode || t === hoveredNode);
    const anyFocusActive =
      roots.size > 0 ||
      selKey !== null ||
      hoveredNode !== null ||
      edgeEndpoints !== null ||
      selectedDept() !== null ||
      store.get().selection?.kind === "grant";
    if (anyFocusActive && !touchesSelection && !touchesEdgeSelectionEndpoint && !touchesHover) {
      return { ...data, hidden: true };
    }

    return {
      ...data,
      label: "",
      forceLabel: false,
      color:
        data.type === "semantic"
          ? themeById(store.get().theme).ui.accent
          : themeById(store.get().theme).map.edge,
    };
  });

  return {
    setHoveredNode(key, refresh = true) {
      if (hoveredNode === key) return;
      hoveredNode = key;
      if (refresh) renderer.refresh({ schedule: true });
    },
    setCameraRatio(ratio) {
      if (cameraRatio === ratio) return;
      const state = store.get();
      const threshold = state.filters.edgeZoomThreshold;
      const edgeVisibilityChanged = cameraRatio > threshold !== ratio > threshold;
      cameraRatio = ratio;

      const clearHover = hoveredNode !== null && isRegionMode(state, ratio);
      if (clearHover) hoveredNode = null;
      // Sigma renders camera movement itself. Reprocess the graph only when a reducer changes.
      if (edgeVisibilityChanged || clearHover) renderer.refresh({ schedule: true });
    },
  };
}

function selectionExistsIn(graph: Graph, selection: Selection): boolean {
  if (selection === null) return true;
  if (selection.kind === "node") return graph.hasNode(selection.key);
  if (selection.kind === "dept") return graph.hasNode(deptNodeKey(selection.id));
  if (selection.kind === "grant") return true;
  // mergeEdge on a mixed graph creates directed edges, and hasEdge checks
  // one direction only.
  return graph.hasEdge(selection.s, selection.t) || graph.hasEdge(selection.t, selection.s);
}

/**
 * Reads coordinates from `getNodeDisplayData`, not graph attributes: the
 * camera lives in Sigma's normalized space, raw layout coordinates send it
 * off screen. Clicking an already visible edge leaves the camera alone, but
 * restoring an edge while zoomed out moves and zooms inside `edgeZoomThreshold`.
 */
export function flyToSelection(
  renderer: Sigma,
  selection: Selection,
  edgeZoomThreshold: number,
): void {
  if (selection === null || selection.kind === "grant") return;

  if (selection.kind === "edge") {
    if (renderer.getCamera().getState().ratio <= edgeZoomThreshold) return;
    const sData = renderer.getNodeDisplayData(selection.s);
    const tData = renderer.getNodeDisplayData(selection.t);
    const fallback = sData ?? tData;
    if (!fallback) return;
    const x = sData && tData ? (sData.x + tData.x) / 2 : fallback.x;
    const y = sData && tData ? (sData.y + tData.y) / 2 : fallback.y;
    const span =
      sData && tData ? Math.max(Math.abs(sData.x - tData.x), Math.abs(sData.y - tData.y)) : 0;
    const ratio = Math.min(edgeZoomThreshold, Math.max(MAP_CONFIG.camera.focusRatio, span * 1.4));
    renderer
      .getCamera()
      .animate(
        { x, y, ratio },
        { duration: MAP_CONFIG.camera.focusDuration, easing: "quadraticInOut" },
      );
    return;
  }

  const key = selection.kind === "node" ? selection.key : deptNodeKey(selection.id);
  const nodeData = renderer.getNodeDisplayData(key);
  if (!nodeData) return;

  // Departments pan without zooming in: regions disappear up close.
  const target =
    selection.kind === "node"
      ? { x: nodeData.x, y: nodeData.y, ratio: MAP_CONFIG.camera.focusRatio }
      : { x: nodeData.x, y: nodeData.y };
  renderer.getCamera().animate(target, {
    duration: MAP_CONFIG.camera.focusDuration,
    easing: "quadraticInOut",
  });
}

export interface BranchView {
  roots: string[];
  hideUnrelated: boolean;
}

export interface SandboxBranch {
  keys: string[];
  roots: string[];
  focus?: string;
}

export function mountReactiveGraph(
  renderer: Sigma,
  store: Store<AppState>,
  data: GraphData,
  pubDetails: PubDetailsByKey,
  proximitySize: (key: string) => number | undefined = () => undefined,
  openSandbox?: (source: HTMLElement, branch: SandboxBranch) => void,
  kept?: BranchView,
) {
  const graph = renderer.getGraph();
  const roots = new Set(kept?.roots);
  const neighborhood = new Set<string>();
  const toggle = document.getElementById("expand-toggle");
  const clear = document.getElementById("expand-clear");
  const count = document.getElementById("expand-count");
  const hideButton = document.getElementById("hide-unrelated");
  const sandboxButton = document.getElementById("branch-sandbox");
  let hideUnrelated = kept?.hideUnrelated ?? false;

  function syncVisibility(state: AppState): void {
    const canHide = state.screen === "app" && state.selection?.kind === "node";
    if (!canHide) hideUnrelated = false;
    if (!hideButton) return;
    hideButton.hidden = !canHide;
    hideButton.textContent = state.lang === "ru" ? "Только связи" : "Connected only";
    hideButton.setAttribute("aria-pressed", String(hideUnrelated));
  }
  function toggleVisibility(): void {
    hideUnrelated = !hideUnrelated;
    syncVisibility(store.get());
    renderer.refresh();
  }
  hideButton?.addEventListener("click", toggleVisibility);
  syncVisibility(store.get());

  function syncExpansion(rebuild: boolean) {
    const { selection, expandSelection, lang } = store.get();
    if (!expandSelection || !selection) {
      roots.clear();
      neighborhood.clear();
    }
    if (rebuild) {
      neighborhood.clear();
      for (const key of roots) {
        if (!graph.hasNode(key)) {
          roots.delete(key);
          continue;
        }
        neighborhood.add(key);
        graph.forEachNeighbor(key, (neighbor) => neighborhood.add(neighbor));
      }
    }
    if (
      expandSelection &&
      selection?.kind === "node" &&
      graph.hasNode(selection.key) &&
      !roots.has(selection.key)
    ) {
      if (roots.size && !neighborhood.has(selection.key)) {
        roots.clear();
        neighborhood.clear();
      }
      roots.add(selection.key);
      neighborhood.add(selection.key);
      graph.forEachNeighbor(selection.key, (neighbor) => neighborhood.add(neighbor));
    }
    if (toggle) {
      toggle.textContent = lang === "ru" ? "Сохранять ветви" : "Keep branches";
      toggle.setAttribute("aria-pressed", String(!!expandSelection));
    }
    if (count)
      count.textContent = expandSelection
        ? (lang === "ru" ? "Раскрыто: " : "Expanded: ") + roots.size
        : "";
    if (clear) {
      clear.hidden = !roots.size;
      clear.textContent = lang === "ru" ? "Сбросить" : "Clear";
    }
    if (sandboxButton) sandboxButton.hidden = !roots.size || !openSandbox;
  }
  if (toggle) toggle.onclick = () => store.set({ expandSelection: !store.get().expandSelection });
  if (clear) clear.onclick = () => store.set({ selection: null });
  if (sandboxButton) {
    sandboxButton.onclick = () => {
      if (!neighborhood.size) return;
      const { selection } = store.get();
      const focus = selection?.kind === "node" ? selection.key : roots.values().next().value;
      openSandbox?.(sandboxButton, { keys: [...neighborhood], roots: [...roots], focus });
    };
  }
  syncExpansion(true);
  const { setHoveredNode, setCameraRatio } = applyGraphStyling(
    renderer,
    store,
    pubDetails,
    proximitySize,
    roots,
    neighborhood,
    () => hideUnrelated,
  );

  function onEnterNode({ node }: { node: string }): void {
    if (isRegionMode(store.get(), renderer.getCamera().getState().ratio)) return;
    setHoveredNode(node);
  }
  function onLeaveNode(): void {
    setHoveredNode(null);
  }
  renderer.on("enterNode", onEnterNode);
  renderer.on("leaveNode", onLeaveNode);

  const camera = renderer.getCamera();
  function onCameraUpdated(state: { ratio: number }): void {
    setCameraRatio(state.ratio);
  }
  camera.on("updated", onCameraUpdated);
  setCameraRatio(camera.getState().ratio);

  let detailCount = pubDetails.size;
  let prev = store.get();
  const unsubscribe = store.subscribe((state) => {
    // Tab and selection can change in one patch (global search), so both
    // checks below run.
    const { tab: prevTab, lang: prevLang, filters: prevFilters, selection: prevSelection } = prev;
    const previousExpansion = prev.expandSelection;
    prev = state;

    const tabChanged = state.tab !== prevTab;
    const selectionChanged = state.selection !== prevSelection;
    const graphChanged =
      tabChanged ||
      state.lang !== prevLang ||
      nodeFiltersChanged(prevFilters, state.filters) ||
      (state.tab === 2 && prevFilters.repoSignals !== state.filters.repoSignals) ||
      prevFilters.minCoauth !== state.filters.minCoauth ||
      prevFilters.minSharedAuthors !== state.filters.minSharedAuthors;
    if (tabChanged) {
      roots.clear();
      neighborhood.clear();
    }
    const wasHidden = hideUnrelated;
    if (tabChanged) hideUnrelated = false;

    if (graphChanged) {
      setHoveredNode(null, false);
      populateGraph(graph, data, state.lang, state.tab, state.filters, pubDetails);
      // The old selection may not exist in the rebuilt graph, and
      // areNeighbors() would throw on it and freeze the render loop.
      if (!selectionExistsIn(graph, state.selection)) {
        store.set({ selection: null });
        return; // the nested notify() already handled it
      }
    }

    syncVisibility(state);
    const expansionChanged = state.expandSelection !== previousExpansion;
    if (graphChanged || selectionChanged || expansionChanged) syncExpansion(graphChanged);

    const detailsChanged = pubDetails.size !== detailCount;
    if (detailsChanged) {
      detailCount = pubDetails.size;
      graph.forEachNode((key) => {
        const detail = pubDetails.get(key);
        if (detail) graph.setNodeAttribute(key, "label", mapLabel("pub", detail.label));
      });
    }

    const enteredRegionMode =
      isRegionMode(state, camera.getState().ratio) &&
      !isRegionMode({ ...state, tab: prevTab, filters: prevFilters }, camera.getState().ratio);
    if (enteredRegionMode) setHoveredNode(null, false);
    const edgeVisibilityChanged = state.filters.edgeZoomThreshold !== prevFilters.edgeZoomThreshold;
    // Node reducers need the completed edge set after a rebuild.
    if (
      graphChanged ||
      enteredRegionMode ||
      selectionChanged ||
      expansionChanged ||
      edgeVisibilityChanged ||
      state.filters.nodeSize !== prevFilters.nodeSize ||
      detailsChanged ||
      hideUnrelated !== wasHidden
    )
      renderer.refresh();
    if (selectionChanged)
      flyToSelection(renderer, state.selection, state.filters.edgeZoomThreshold);
  });

  return {
    captureBranches(): BranchView {
      return { roots: [...roots], hideUnrelated };
    },
    restoreBranches(view: BranchView): void {
      roots.clear();
      for (const key of view.roots) roots.add(key);
      hideUnrelated = view.hideUnrelated;
      syncExpansion(true);
      syncVisibility(store.get());
      renderer.refresh();
    },
    unmount(): void {
      if (toggle) toggle.onclick = null;
      if (clear) clear.onclick = null;
      if (sandboxButton) sandboxButton.onclick = null;
      hideButton?.removeEventListener("click", toggleVisibility);
      renderer.off("enterNode", onEnterNode);
      renderer.off("leaveNode", onLeaveNode);
      camera.off("updated", onCameraUpdated);
      unsubscribe();
    },
  };
}
