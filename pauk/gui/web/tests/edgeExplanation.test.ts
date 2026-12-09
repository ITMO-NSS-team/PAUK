import Graph from "graphology";
import type Sigma from "sigma";
import { describe, expect, it, vi } from "vitest";
import { Store, type AppState } from "../src/core/state";
import { mountEdgeExplanation } from "../src/features/edgeExplanation";

function fixture(sourceLabel = "<img src=x onerror=alert(1)>", targetLabel = "Other") {
  const graph = new Graph();
  graph.addNode("a", { label: sourceLabel });
  graph.addNode("b", { label: targetLabel });
  const edge = graph.addEdge("a", "b", {
    weight: 1,
    via: ["pub", "semantic"],
    semantic_score: 0.75,
  });
  const container = document.createElement("div");
  document.body.append(container);
  const events = new Map<string, (value?: unknown) => void>();
  const cameraEvents = new Map<string, () => void>();
  const camera = {
    getState: () => ({ ratio: 0.1 }),
    on: (event: string, callback: () => void) => cameraEvents.set(event, callback),
    off: vi.fn(),
  };
  const renderer = {
    getGraph: () => graph,
    getContainer: () => container,
    getCamera: () => camera,
    getEdgeDisplayData: () => ({ hidden: false }),
    on: (event: string, callback: (value?: unknown) => void) => events.set(event, callback),
    off: vi.fn(),
  } as unknown as Sigma;
  const store = new Store<AppState>({
    screen: "app",
    tab: 2,
    lang: "ru",
    theme: "dark",
    selection: null,
    filters: {
      minCoauth: 1,
      minSharedAuthors: 1,
      yearMax: 2026,
      showNoDeptAuthors: true,
      showNoDeptPubs: true,
      showExternalAuthors: false,
      showIsolatedAuthors: false,
      edgeZoomThreshold: 0.4,
      showRegions: { 1: false, 2: false, 3: false },
      regionZoomThreshold: 0.6,
      regionMinNodes: 10,
    },
  });
  const unmount = mountEdgeExplanation(renderer, store);
  const tooltip = container.querySelector<HTMLElement>("[role=tooltip]");
  if (!tooltip) throw new Error("missing tooltip");
  return {
    store,
    tooltip,
    enter: () => events.get("enterEdge")?.({ edge, event: { x: 10, y: 10 } }),
    leave: () => events.get("leaveEdge")?.(),
    move: () => events.get("moveBody")?.({ event: { x: 11, y: 11 } }),
    cameraUpdate: () => cameraEvents.get("updated")?.(),
    cleanup: () => {
      unmount();
      container.remove();
    },
    container,
  };
}

describe("repository edge hover", () => {
  it("keeps long endpoint labels in the tooltip", () => {
    const source = "repository_".repeat(12);
    const target = "another_".repeat(12);
    const f = fixture(source, target);
    try {
      f.enter();
      expect(f.tooltip.hidden).toBe(false);
      expect(f.tooltip.textContent).toContain(`${source} ↔ ${target}`);
    } finally {
      f.cleanup();
    }
  });

  it("shows endpoint keys when legacy graph labels are empty", () => {
    const f = fixture("", "  ");
    try {
      f.enter();
      expect(f.tooltip.textContent).toContain("a ↔ b\n");
      expect(f.tooltip.textContent).toContain("cosine 0.750");
    } finally {
      f.cleanup();
    }
  });

  it("shows all reasons and cosine as safe text, then clears on leave and unmount", () => {
    const f = fixture();
    try {
      f.enter();
      expect(f.tooltip.hidden).toBe(false);
      expect(f.tooltip.textContent).toContain("Общая публикация");
      expect(f.tooltip.textContent).toContain("cosine 0.750");
      expect(f.tooltip.textContent).toContain("<img src=x");
      expect(f.tooltip.querySelector("img")).toBeNull();
      f.leave();
      expect(f.tooltip.hidden).toBe(true);
      expect(f.tooltip.textContent).toBe("");
    } finally {
      f.cleanup();
    }
    expect(f.container.querySelector("[role=tooltip]")).toBeNull();
  });

  it("hides stale explanations on camera, filter, language and tab changes", () => {
    const f = fixture();
    try {
      f.enter();
      f.cameraUpdate();
      expect(f.tooltip.hidden).toBe(true);
      f.move();
      expect(f.tooltip.hidden).toBe(false);
      f.store.set({ lang: "en" });
      expect(f.tooltip.hidden).toBe(true);
      f.move();
      expect(f.tooltip.hidden).toBe(true);
      f.enter();
      expect(f.tooltip.textContent).toContain("Shared publication");
      f.store.set({ filters: { ...f.store.get().filters, edgeZoomThreshold: 0.01 } });
      f.enter();
      expect(f.tooltip.hidden).toBe(true);
      f.store.set({ tab: 1 });
      f.enter();
      expect(f.tooltip.hidden).toBe(true);
    } finally {
      f.cleanup();
    }
  });
});
