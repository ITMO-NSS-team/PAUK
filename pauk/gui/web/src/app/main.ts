import Graph from "graphology";
import Sigma from "sigma";
import type { CameraState } from "sigma/types";
import type { AuthorDetail, GraphData, PubDetail, RepoDetail, NodeKind } from "../contracts/graph";
import { DATA_CONFIG, FILTER_CONFIG, MAP_CONFIG } from "../core/config";
import { loadGraphData } from "../core/data";
import { DetailLoader, type DetailResource } from "../core/details";
import { requireElement, showLoadError } from "../core/dom";
import { t } from "../core/i18n";
import { loggedStep } from "../core/log";
import { isRegionMode, Store, type AppState, type TabId } from "../core/state";
import { themeById } from "../core/themes";
import { parseUrlState } from "../core/url";
import { mountFilters, mountHiddenAuthorReveal } from "../features/filters";
import { mountDetailErrors } from "../features/detailErrors";
import { mountPanelToggles } from "../features/panelToggles";
import { mountMobilePanels } from "../features/mobilePanels";
import { mountGlobalSearch } from "../features/globalSearch";
import { mountPanel, type NodeDetails } from "../features/panels";
import { mountSandbox } from "../features/sandbox";
import { sandboxCopy } from "../features/sandbox/copy";
import { mountZoomControls } from "../features/zoomControls";
import { mountSelection } from "../features/selection";
import { mountStart } from "../features/start";
import { mountTabs } from "../features/tabs";
import { mountThemePicker } from "../features/themePicker";
import { mountUrlSync } from "../features/urlSync";
import { mountNodeProximity } from "../map/proximity";
import {
  flyToSelection,
  mountReactiveGraph,
  populateGraph,
  type BranchView,
  type SandboxBranch,
} from "../map/build";
import { mountRegions } from "../map/regions";
import { drawNodeLabels, type LabelNode } from "../map/labels";
import { RepositoryEdgeProgram, SemanticEdgeProgram } from "../map/semanticEdgeProgram";
import { mountEdgeExplanation } from "../features/edgeExplanation";
import { DEFAULT_REPO_SIGNALS } from "../core/repoEdges";

const store = new Store<AppState>({
  screen: "menu",
  tab: 1,
  lang: "en",
  theme: "dark",
  selection: null,
  filters: {
    repoSignals: { ...DEFAULT_REPO_SIGNALS },
    minCoauth: 1,
    minSharedAuthors: 1,
    yearMax: FILTER_CONFIG.year.max,
    showNoDeptAuthors: true,
    showNoDeptPubs: true,
    showExternalAuthors: false,
    showIsolatedAuthors: false,
    nodeSize: FILTER_CONFIG.nodeSize.default,
    edgeZoomThreshold: FILTER_CONFIG.edgeZoom.default,
    labelZoomThreshold: FILTER_CONFIG.labelZoom.default,
    showRegions: { ...FILTER_CONFIG.showRegions },
    regionZoomThreshold: FILTER_CONFIG.regionZoom.default,
    regionMinNodes: FILTER_CONFIG.regionMinNodes.default,
  },
});

themeById(store.get().theme).apply(document.documentElement);
let appliedTheme = store.get().theme;
store.subscribe((state) => {
  if (state.theme === appliedTheme) return;
  appliedTheme = state.theme;
  themeById(state.theme).apply(document.documentElement);
});

const start = mountStart(store);
mountThemePicker(store);
start.setBootStage("loading");

loggedStep("graph-data.json", () => loadGraphData(DATA_CONFIG.graphDataUrl))
  .then((data) => {
    start.setBootStage("rendering");
    // Separate from the .catch() below, so a render failure is not reported
    // as a data loading failure.
    try {
      renderApp(data);
    } catch (error: unknown) {
      console.error("[rendering] failed after graph-data.json loaded:", error);
      start.setBootStage("error");
      start.hideBootOnError();
      showLoadError(t("start.errorRender", store.get().lang));
    }
  })
  .catch((error: unknown) => {
    console.error("[graph-data.json] failed to load:", error);
    start.setBootStage("error");
    start.hideBootOnError();
    showLoadError(
      `${t("start.errorFetch", store.get().lang)} (${DATA_CONFIG.graphDataUrl}). ${t("start.errorFetchHint", store.get().lang)}`,
    );
  });

function renderApp(data: GraphData): void {
  const pubDetailsByKey = new Map<string, PubDetail>();
  const authorDetailsByKey = new Map<string, AuthorDetail>();
  const repoDetailsByKey = new Map<string, RepoDetail>();
  const resources = {
    author: new DetailLoader(DATA_CONFIG.authorDetailsUrl, authorDetailsByKey, () =>
      store.notify(),
    ),
    pub: new DetailLoader(DATA_CONFIG.pubDetailsUrl, pubDetailsByKey, () => store.notify()),
    repo: new DetailLoader(DATA_CONFIG.repoDetailsUrl, repoDetailsByKey, () => store.notify()),
  };
  const details = {
    authors: authorDetailsByKey,
    publications: pubDetailsByKey,
    repositories: repoDetailsByKey,
  };
  const sandbox = mountSandbox(
    requireElement("sandbox") as HTMLDialogElement,
    store,
    data,
    details,
    () => {
      if (history.state?.sandboxBack) history.back();
      else store.set({ screen: "menu" });
    },
  );
  const sandboxButtons = [requireElement("menu-sandbox"), requireElement("map-sandbox")];
  const branchSandbox = requireElement("branch-sandbox");
  let sandboxInvoker: HTMLElement | null = null;
  let sandboxInput: SandboxBranch | undefined;

  function openSandbox(source: HTMLElement, branch?: SandboxBranch): void {
    sandboxInvoker = source;
    sandboxInput = branch;
    store.set({ screen: "sandbox" });
  }

  function labelSandboxButtons({ lang }: AppState): void {
    for (const button of sandboxButtons) button.textContent = sandboxCopy[lang].open;
    branchSandbox.textContent = sandboxCopy[lang].send;
  }
  for (const button of sandboxButtons) button.addEventListener("click", () => openSandbox(button));
  labelSandboxButtons(store.get());
  store.subscribe(labelSandboxButtons);

  let map: ReturnType<typeof mountMainMap> | null = null;
  let suspendedMap: { tab: TabId; camera: CameraState; kept: BranchView } | null = null;
  let sandboxOpen = false;
  let detailsStarted = false;
  mountHiddenAuthorReveal(store, data);
  store.set(parseUrlState(location.search, data));
  mountUrlSync(store, data, {
    camera: {
      getState: () => map?.camera.getState() ?? { x: 0.5, y: 0.5, ratio: 1, angle: 0 },
      animate: async (target, options) => {
        await map?.camera.animate(target, options);
      },
    },
    button: requireElement("map-back"),
    captureBranches: () => map?.graphView.captureBranches(),
    restoreBranches: (view) => map?.graphView.restoreBranches(view),
  });
  mountMobilePanels(store);
  mountPanelToggles(store);
  mountDetailErrors(store, resources);
  mountTabs(
    requireElement("tab-buttons"),
    requireElement("tab-content"),
    store,
    data,
    pubDetailsByKey,
    repoDetailsByKey,
    authorDetailsByKey,
  );
  mountFilters(store);
  mountGlobalSearch(store, data, pubDetailsByKey, repoDetailsByKey, authorDetailsByKey);

  function switchScreen({ screen, tab }: AppState): void {
    if (screen !== "app" && map) {
      const current = map;
      map = null;
      const snapshot = current.dispose();
      suspendedMap = screen === "sandbox" ? { tab, ...snapshot } : null;
    }
    if (screen !== "sandbox" && sandboxOpen) {
      sandboxOpen = false;
      sandbox.close();
    }
    if (screen === "app" && !map) {
      const previous = suspendedMap?.tab === tab ? suspendedMap : null;
      suspendedMap = null;
      map = mountMainMap(data, details, resources, openSandbox, previous);
    }
    if (screen === "sandbox" && !sandboxOpen) {
      sandboxOpen = true;
      const input = sandboxInput;
      sandboxInput = undefined;
      sandbox.open(input);
    } else if (screen !== "sandbox" && sandboxInvoker) {
      sandboxInvoker.focus();
      sandboxInvoker = null;
    }
    if (screen !== "menu" && !detailsStarted) {
      detailsStarted = true;
      for (const resource of Object.values(resources)) void resource.load();
    }
  }

  store.subscribe(switchScreen);
  switchScreen(store.get());

  start.finishBoot();
}

function mountMainMap(
  data: GraphData,
  details: NodeDetails,
  resources: Record<NodeKind, DetailResource>,
  openSandbox: (source: HTMLElement, branch?: SandboxBranch) => void,
  previous: { camera: CameraState; kept: BranchView } | null,
) {
  const {
    publications: pubDetailsByKey,
    authors: authorDetailsByKey,
    repositories: repoDetailsByKey,
  } = details;
  const container = requireElement("map");
  container.style.background = themeById(store.get().theme).map.background;

  const graph = new Graph();
  const initial = store.get();
  populateGraph(graph, data, initial.lang, initial.tab, initial.filters, pubDetailsByKey);

  const candidates: LabelNode[] = [];
  const selected: LabelNode[] = [];
  const hovered: LabelNode[] = [];
  const forced: LabelNode[] = [];
  const renderer = new Sigma(graph, container, {
    // Hidden browser panes can temporarily report zero size; ResizeObserver restores the canvas.
    allowInvalidContainer: true,
    stagePadding: MAP_CONFIG.fitPadding,
    enableEdgeEvents: true,
    renderEdgeLabels: true,
    edgeLabelColor: { color: themeById(store.get().theme).ui.text },
    edgeProgramClasses: { repo: RepositoryEdgeProgram, semantic: SemanticEdgeProgram },
    enableCameraRotation: false,
    defaultDrawNodeHover: (_context, nodeData) => {
      const ratio = renderer.getCamera().getState().ratio;
      if (nodeData.highlighted) selected.push(nodeData);
      else if (!isRegionMode(store.get(), ratio)) hovered.push(nodeData);
    },
    defaultDrawNodeLabel: (_context, node) => (node.forceLabel ? forced : candidates).push(node),
    // The camera threshold and collision check decide which candidate labels fit.
    labelRenderedSizeThreshold: 0,
    labelDensity: MAP_CONFIG.node.labelDensity,
    zoomingRatio: MAP_CONFIG.camera.zoomingRatio,
    maxCameraRatio: MAP_CONFIG.camera.maxRatio,
  });

  renderer.on("beforeRender", () => {
    candidates.length = 0;
    selected.length = 0;
    hovered.length = 0;
    forced.length = 0;
  });
  renderer.on("afterRender", () => {
    const threshold = store.get().filters.labelZoomThreshold ?? FILTER_CONFIG.labelZoom.default;
    const context = renderer.getCanvases().labels?.getContext("2d");
    if (context)
      drawNodeLabels(
        context,
        selected.concat(hovered, forced, candidates),
        renderer.getSettings(),
        themeById(store.get().theme).map.labelHalo,
        renderer.getCamera().getState().ratio <= threshold,
      );
  });

  const camera = renderer.getCamera();
  const proximitySize = mountNodeProximity(
    renderer,
    () => !isRegionMode(store.get(), camera.getState().ratio),
  );
  const graphView = mountReactiveGraph(
    renderer,
    store,
    data,
    pubDetailsByKey,
    proximitySize,
    openSandbox,
    previous?.kept,
  );
  let mapTheme = initial.theme;
  const unsubscribeTheme = store.subscribe((state) => {
    if (state.theme === mapTheme) return;
    mapTheme = state.theme;
    container.style.background = themeById(state.theme).map.background;
    renderer.setSetting("edgeLabelColor", { color: themeById(state.theme).ui.text });
    renderer.refresh();
  });
  const regions = mountRegions(renderer, store, data);
  const unmountExplanation = mountEdgeExplanation(renderer, store);
  const unmountSelection = mountSelection(renderer, store, regions.deptAtViewport);
  const unmountPanel = mountPanel(
    store,
    data,
    pubDetailsByKey,
    authorDetailsByKey,
    repoDetailsByKey,
    resources,
  );
  const unmountZoom = mountZoomControls(camera, store);
  const resize = new ResizeObserver(() => renderer.refresh());
  resize.observe(container);
  if (previous) camera.setState(previous.camera);
  else if (initial.selection) {
    renderer.refresh();
    flyToSelection(renderer, initial.selection, initial.filters.edgeZoomThreshold);
  }

  return {
    camera,
    graphView,
    dispose() {
      const state = camera.getState();
      regions.unmount();
      const kept = graphView.captureBranches();
      graphView.unmount();
      unmountExplanation();
      unmountSelection();
      unmountPanel();
      unmountZoom();
      unsubscribeTheme();
      resize.disconnect();
      renderer.kill();
      graph.clear();
      return { camera: state, kept };
    },
  };
}
