import { describe, expect, it } from "vitest";
import { layoutNetwork } from "../src/features/sandbox/layout";
import { buildSandboxTopology, pathTo, shortestPaths } from "../src/features/sandbox/topology";
import { loadSampleGraphData } from "./fixtures";

describe("sandbox distance", () => {
  it("preserves mixed repository reasons and cosine in both directions", async () => {
    const sample = await loadSampleGraphData();
    const { links, repoEdge } = buildSandboxTopology({
      ...sample,
      repo_edges: [{ s: "R1", t: "R2", w: 1, via: ["owner", "semantic"], semantic_score: 0.81 }],
    });

    expect(links.get("R2")?.get("R1")).toBe("relatedRepos");
    expect(repoEdge("R2", "R1")).toEqual(repoEdge("R1", "R2"));
    expect(repoEdge("R1", "R2")).toMatchObject({
      via: ["owner", "semantic"],
      semantic_score: 0.81,
    });
  });

  it("uses the shortest path across entity types regardless of direction or weight", async () => {
    const data = await loadSampleGraphData();
    const { links } = buildSandboxTopology(data);

    expect(links.get("R1")?.get("P1")).toBe("implementation");
    expect(links.get("P1")?.get("R1")).toBe("implementation");
    expect(pathTo(shortestPaths(links, ["A2"]), "R1")).toEqual(["A2", "P1", "R1"]);
    expect(pathTo(shortestPaths(links, ["R1"]), "A1")).toEqual(["R1", "A1"]);
  });

  it("finds any path from a workspace, ignores dangling edges and leaves isolated nodes disconnected", async () => {
    const sample = await loadSampleGraphData();
    const { links } = buildSandboxTopology({
      ...sample,
      coauth_edges: [],
      pub_edges: [],
      repo_edges: [],
      repo_author_edges: [],
      repo_pub_edges: [...sample.repo_pub_edges, { s: "R5", t: "missing" }],
      all_edges: [...sample.all_edges, { s: "A1", t: "missing" }],
    });

    const fromWorkspace = shortestPaths(links, ["A1", "A4"]);
    expect(pathTo(fromWorkspace, "R2")).toEqual(["A4", "P3", "R2"]);
    expect(pathTo(fromWorkspace, "R5")).toEqual([]);
    expect(pathTo(fromWorkspace, "missing")).toEqual([]);
  });

  it("can follow an equally short path entirely within the workspace", async () => {
    const sample = await loadSampleGraphData();
    const { links } = buildSandboxTopology({ ...sample, coauth_edges: [] });
    const fullPath = pathTo(shortestPaths(links, ["A2"]), "A1");
    const visiblePath = pathTo(shortestPaths(links, ["A2"], new Set(["A2", "P5", "A1"])), "A1");

    expect(fullPath).toEqual(["A2", "P1", "A1"]);
    expect(visiblePath).toEqual(["A2", "P5", "A1"]);
  });
});

describe("sandbox network layout", () => {
  it("lays out connected groups and isolates using only selected edges", async () => {
    const data = await loadSampleGraphData();
    const { links } = buildSandboxTopology(data);
    const picked = new Set(["A2", "P1", "R1", "P6", "A8", "R5"]);
    const first = layoutNetwork(picked, links);
    expect(first).toEqual(layoutNetwork(picked, links));
    expect(new Set(first.points.keys())).toEqual(picked);

    const positions = [...first.points.values()];
    expect(new Set(positions.map(({ x, y }) => `${x}/${y}`)).size).toBe(picked.size);
    expect(
      positions.every(({ x, y }) => x > 0 && x < first.width && y > 0 && y < first.height),
    ).toBe(true);
    expect(first.points.get("P1")?.y).toBeCloseTo(first.points.get("R1")?.y ?? 0);
    expect(first.points.get("R5")).not.toEqual(first.points.get("P6"));
  });
});
