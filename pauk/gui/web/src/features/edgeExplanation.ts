import type Sigma from "sigma";
import type { SigmaEdgeEventPayload, SigmaStageEventPayload } from "sigma/types";
import { describeRepoEdge } from "../core/repoEdges";
import { isRegionMode, type AppState, type Store } from "../core/state";

/** Hover is transient; persistent edge labels belong to selection in the reducer. */
export function mountEdgeExplanation(renderer: Sigma, store: Store<AppState>): () => void {
  const container = renderer.getContainer();
  const tooltip = document.createElement("div");
  tooltip.className = "edge-tooltip";
  tooltip.setAttribute("role", "tooltip");
  tooltip.hidden = true;
  container.append(tooltip);
  let active: string | null = null;
  let hovered: string | null = null;
  let point = { x: 0, y: 0 };

  function hide(): void {
    active = null;
    tooltip.hidden = true;
    tooltip.textContent = "";
  }

  function position(): void {
    const x = Math.max(8, Math.min(point.x + 12, container.clientWidth - tooltip.offsetWidth - 8));
    const y = Math.max(
      8,
      Math.min(point.y + 12, container.clientHeight - tooltip.offsetHeight - 8),
    );
    tooltip.style.left = `${x}px`;
    tooltip.style.top = `${y}px`;
  }

  function show(edge: string, cursor: { x: number; y: number }): void {
    const state = store.get();
    const ratio = renderer.getCamera().getState().ratio;
    if (
      state.screen !== "app" ||
      state.tab !== 2 ||
      isRegionMode(state, ratio) ||
      ratio > state.filters.edgeZoomThreshold ||
      renderer.getEdgeDisplayData(edge)?.hidden
    )
      return;
    const graph = renderer.getGraph();
    if (!graph.hasEdge(edge)) return;
    const [s, target] = graph.extremities(edge);
    const attrs = graph.getEdgeAttributes(edge);
    tooltip.textContent =
      `${graph.getNodeAttribute(s, "label")?.trim() || s} ↔ ${graph.getNodeAttribute(target, "label")?.trim() || target}\n` +
      describeRepoEdge(
        { s, t: target, w: attrs.weight, via: attrs.via, semantic_score: attrs.semantic_score },
        state.lang,
        state.filters.repoSignals,
      );
    active = edge;
    point = cursor;
    tooltip.hidden = false;
    position();
  }

  function enter({ edge, event }: SigmaEdgeEventPayload): void {
    hovered = edge;
    show(edge, event);
  }

  function leave(): void {
    hovered = null;
    hide();
  }

  function moveBody({ event }: SigmaStageEventPayload): void {
    if (hovered !== null) show(hovered, event);
  }

  function move(event: PointerEvent): void {
    if (active === null) return;
    const rect = container.getBoundingClientRect();
    point = { x: event.clientX - rect.left, y: event.clientY - rect.top };
    position();
  }

  let previous = store.get();
  const unsubscribe = store.subscribe((state) => {
    if (state !== previous) {
      hovered = null;
      hide();
    }
    previous = state;
  });
  const camera = renderer.getCamera();
  camera.on("updated", hide);
  renderer.on("enterEdge", enter);
  renderer.on("leaveEdge", leave);
  renderer.on("moveBody", moveBody);
  container.addEventListener("pointermove", move);
  container.addEventListener("pointerleave", leave);
  return () => {
    unsubscribe();
    camera.off("updated", hide);
    renderer.off("enterEdge", enter);
    renderer.off("leaveEdge", leave);
    renderer.off("moveBody", moveBody);
    container.removeEventListener("pointermove", move);
    container.removeEventListener("pointerleave", leave);
    tooltip.remove();
  };
}
