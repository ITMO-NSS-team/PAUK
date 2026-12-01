import { describe, expect, it } from "vitest";
import type { Edge } from "../src/contracts/graph";
import {
  DEFAULT_REPO_SIGNALS,
  describeRepoEdge,
  isSemanticOnly,
  repoEdgeVisible,
} from "../src/core/repoEdges";

const pair: Edge = { s: "a", t: "b", w: 1, via: ["pub", "semantic"], semantic_score: 0.71234 };

describe("repository edge reasons", () => {
  it("uses OR for mixed reasons, with similarity off by default", () => {
    expect(repoEdgeVisible(pair)).toBe(true);
    expect(repoEdgeVisible({ ...pair, via: ["semantic"] })).toBe(false);
    expect(repoEdgeVisible(pair, { ...DEFAULT_REPO_SIGNALS, pub: false, semantic: true })).toBe(
      true,
    );
    expect(repoEdgeVisible(pair, { ...DEFAULT_REPO_SIGNALS, pub: false })).toBe(false);
  });

  it("keeps legacy edges without inventing a semantic reason", () => {
    for (const via of [undefined, []]) {
      expect(repoEdgeVisible({ ...pair, via })).toBe(true);
      expect(isSemanticOnly({ via })).toBe(false);
    }
    expect(isSemanticOnly(pair)).toBe(false);
    expect(isSemanticOnly({ via: ["semantic", "semantic"] })).toBe(true);
  });

  it("explains all reasons, including disabled ones, and preserves the cosine", () => {
    const text = describeRepoEdge(pair, "ru");
    expect(text).toContain("Общая публикация");
    expect(text).toContain("Сходство описаний (эксперимент) (фильтр выключен)");
    expect(text).toContain("cosine 0.712");
    expect(describeRepoEdge({ s: "a", t: "b", w: 1 }, "en")).toBe("Connection reason unavailable");
  });
});
