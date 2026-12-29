import { UndirectedGraph } from "graphology";
import Sigma from "sigma";
import { createNormalizationFunction } from "sigma/utils";
import type { CameraState } from "sigma/types";
import type { GraphData, NodeKind } from "../../contracts/graph";
import { FILTER_CONFIG, MAP_CONFIG } from "../../core/config";
import type { Lang } from "../../core/i18n";
import type { Theme } from "../../core/themes";
import { noDeptId } from "../../map/build";
import { drawNodeLabels, type LabelNode } from "../../map/labels";
import { NODE_SHAPES } from "../../map/nodeShapes";
import { mountNodeProximity } from "../../map/proximity";
import { mountRegionLayers, type RegionPoint } from "../../map/regions";
import type { DisplaySettings } from "../filterControls";
import type { DiagramEdge } from "./diagram";
import type { NetworkLayout } from "./layout";

const REGION_MIN_SPACING = 26;

interface NetworkNode {
  kind: NodeKind;
  dept: number;
  label: string;
  color: string;
}

export function mountSandboxNetwork(
  container: HTMLElement,
  data: GraphData,
  theme: () => Theme,
  lang: () => Lang,
  onSelect: (key: string) => void,
  display: () => DisplaySettings,
) {
  const graph = new UndirectedGraph();
  const candidates: LabelNode[] = [];
  const selected: LabelNode[] = [];
  const hovered: LabelNode[] = [];
  let active: string | null = null;
  let anchor: string | null = null;
  let branchRoots: ReadonlySet<string> = new Set();
  let hover: string | null = null;
  let emphasizedEdges = new Set<string>();
  let routeNodes = new Set<string>();
  let previousLayout: NetworkLayout | null = null;
  let edgeRatio = 1;
  let regionPoints: RegionPoint[] = [];
  let regionMinNodes = display().regionMinNodes;
  const excludedDept = noDeptId(data);
  let proximitySize: (key: string) => number | undefined = () => undefined;

  const renderer = new Sigma(graph, container, {
    nodeProgramClasses: NODE_SHAPES,
    stagePadding: MAP_CONFIG.fitPadding,
    zoomingRatio: MAP_CONFIG.camera.zoomingRatio,
    maxCameraRatio: MAP_CONFIG.camera.maxRatio,
    allowInvalidContainer: true,
    enableCameraRotation: false,
    labelDensity: MAP_CONFIG.node.labelDensity,
    labelRenderedSizeThreshold: 0,
    zIndex: true,
    defaultDrawNodeLabel: (_context, node) => (node.forceLabel ? selected : candidates).push(node),
    defaultDrawNodeHover: (_context, node) => hovered.push(node),
    nodeReducer(key, node) {
      const keepLabel = key === active || key === anchor || branchRoots.has(key);
      const focus = keepLabel || key === hover;
      const neighbor = routeNodes.has(key) || (hover !== null && graph.areNeighbors(hover, key));
      return {
        ...node,
        size:
          (focus ? MAP_CONFIG.node.radiusSelected : Math.max(node.size, proximitySize(key) ?? 0)) *
          (display().nodeSize / FILTER_CONFIG.nodeSize.default),
        forceLabel: focus || (graph.order <= 36 && neighbor),
        keepLabel,
        zIndex: focus ? 1 : 0,
      };
    },
    edgeReducer(edge, attributes) {
      const [from, to] = graph.extremities(edge);
      const kept =
        emphasizedEdges.has(edge) ||
        from === anchor ||
        to === anchor ||
        branchRoots.has(from) ||
        branchRoots.has(to);
      if (!kept && edgeRatio > display().edgeZoomThreshold) return { ...attributes, hidden: true };
      const isFocused = kept || (hover !== null && graph.hasExtremity(edge, hover));
      const { map, colorScheme } = theme();
      const contextColor =
        graph.order > 30 || hover !== null
          ? colorScheme === "dark"
            ? "rgba(157, 157, 157, 0.1)"
            : "rgba(60, 60, 60, 0.12)"
          : map.edge;
      return {
        ...attributes,
        size: isFocused ? MAP_CONFIG.edge.widthSelected : MAP_CONFIG.edge.width,
        color: isFocused ? map.edgeSelected : contextColor,
        zIndex: isFocused ? 1 : 0,
      };
    },
  });
  const camera = renderer.getCamera();
  const regions = mountRegionLayers(
    renderer,
    data,
    () => ({
      selection: null,
      lang: lang(),
      theme: theme().id,
      showRegions: true,
      regionZoomThreshold: display().regionZoomThreshold,
    }),
    false,
  );
  camera.on("updated", ({ ratio }) => {
    const threshold = display().edgeZoomThreshold;
    const crossed = edgeRatio > threshold !== ratio > threshold;
    edgeRatio = ratio;
    if (crossed) renderer.refresh({ schedule: true });
  });
  proximitySize = mountNodeProximity(renderer);

  renderer.on("beforeRender", () => {
    candidates.length = 0;
    selected.length = 0;
    hovered.length = 0;
  });
  renderer.on("afterRender", () => {
    const context = renderer.getCanvases().labels?.getContext("2d");
    if (context) {
      drawNodeLabels(
        context,
        hovered.concat(selected, candidates),
        renderer.getSettings(),
        theme().map.labelHalo,
        camera.ratio <= display().labelZoomThreshold,
      );
    }
  });

  function setHover(key: string | null): void {
    hover = key;
    container.style.cursor = key === null ? "" : "pointer";
    renderer.refresh({ schedule: true });
  }
  renderer.on("enterNode", ({ node }) => setHover(node));
  renderer.on("leaveNode", () => setHover(null));
  renderer.on("clickNode", ({ node }) => onSelect(node));
  renderer.on("clickStage", ({ event }) => {
    let nearest: string | null = null;
    let distance = 7;
    graph.forEachNode((key) => {
      const node = renderer.getNodeDisplayData(key);
      if (!node) return;
      const point = renderer.framedGraphToViewport(node);
      const candidate = Math.hypot(point.x - event.x, point.y - event.y);
      if (candidate < distance) {
        nearest = key;
        distance = candidate;
      }
    });
    if (nearest !== null) onSelect(nearest);
  });
  function onPointerLeave(): void {
    if (hover !== null) setHover(null);
  }
  container.addEventListener("pointerleave", onPointerLeave);
  const resize = new ResizeObserver(() => {
    if (container.clientWidth && container.clientHeight) renderer.refresh({ schedule: true });
  });
  resize.observe(container);

  return {
    render(
      layout: NetworkLayout,
      edges: DiagramEdge[],
      selectedKey: string | null,
      anchorKey: string | null,
      roots: ReadonlySet<string>,
      describe: (key: string) => NetworkNode,
    ) {
      active = selectedKey;
      anchor = anchorKey;
      branchRoots = roots;
      emphasizedEdges = new Set();
      routeNodes = new Set();
      for (const { from, to, highlighted } of edges) {
        if (!highlighted) continue;
        emphasizedEdges.add(JSON.stringify([from, to]));
        routeNodes.add(from);
        routeNodes.add(to);
      }

      if (previousLayout !== layout) {
        previousLayout = layout;
        hover = null;
        container.style.cursor = "";
        graph.clear();
        regionPoints = [];
        // Keep enough space around a tiny or flat component for labels and picking.
        renderer.setCustomBBox({ x: [0, layout.width], y: [0, layout.height] });
        for (const [key, point] of layout.points) {
          const { kind, label, color, dept } = describe(key);
          const y = layout.height - point.y;
          if (dept !== excludedDept) regionPoints.push({ x: point.x, y, dept });
          graph.addNode(key, {
            x: point.x,
            y,
            type: kind,
            size: MAP_CONFIG.node.radius,
            label,
            color,
          });
        }
        for (const { from, to } of edges)
          graph.addEdgeWithKey(JSON.stringify([from, to]), from, to);
        regions.rebuild(regionPoints, regionMinNodes, REGION_MIN_SPACING);
        camera.setState({ x: 0.5, y: 0.5, ratio: 1 });
      } else {
        for (const key of graph.nodes()) {
          const { label, color } = describe(key);
          if (
            graph.getNodeAttribute(key, "label") !== label ||
            graph.getNodeAttribute(key, "color") !== color
          ) {
            graph.mergeNodeAttributes(key, { label, color });
          }
        }
      }
      container.style.background = theme().map.background;
      renderer.refresh({ schedule: true });
    },
    showNode(key: string) {
      if (!previousLayout || graph.order < 2) return;
      const point = previousLayout.points.get(key);
      const bounds = renderer.getCustomBBox();
      if (!point || !bounds) return;
      // Sigma refresh can leave its display cache in graph coordinates until the next render.
      const center = createNormalizationFunction(bounds)({
        x: point.x,
        y: previousLayout.height - point.y,
      });
      const ratio = Math.min(camera.ratio, graph.order > 24 ? 0.45 : 0.8);
      void camera.animate(
        { ...center, ratio },
        { duration: MAP_CONFIG.camera.focusDuration, easing: "quadraticInOut" },
      );
    },
    zoom(delta: number | "fit") {
      if (delta === "fit") void camera.animatedReset();
      else if (delta > 0) void camera.animatedZoom(MAP_CONFIG.camera.zoomingRatio);
      else void camera.animatedUnzoom(MAP_CONFIG.camera.zoomingRatio);
    },
    getCamera: () => camera.getState(),
    restoreCamera: (state: CameraState) => camera.setState(state),
    refresh() {
      if (regionMinNodes !== display().regionMinNodes) {
        regionMinNodes = display().regionMinNodes;
        regions.rebuild(regionPoints, regionMinNodes, REGION_MIN_SPACING);
      }
      renderer.refresh({ schedule: true });
    },
    dispose() {
      resize.disconnect();
      container.removeEventListener("pointerleave", onPointerLeave);
      regions.unmount();
      renderer.kill();
      graph.clear();
    },
  };
}
