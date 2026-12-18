import { describe, expect, it } from "vitest";
import type { PubDetail, RepoDetail } from "../src/contracts/graph";
import { indexDetailsByKey } from "../src/core/data";
import { buildSearchIndex, deptHitKey, parseDeptHitKey, searchHits } from "../src/features/search";
import {
  loadSampleAuthorDetails,
  loadSampleGraphData,
  loadSamplePubDetails,
  loadSampleRepoDetails,
} from "./fixtures";

const NO_PUB_DETAILS = new Map<string, PubDetail>();
const NO_REPO_DETAILS = new Map<string, RepoDetail>();

describe("deptHitKey / parseDeptHitKey", () => {
  it("parsing returns the same number that was encoded", () => {
    for (const id of [0, 1, 42]) {
      expect(parseDeptHitKey(deptHitKey(id))).toBe(id);
    }
  });
});

describe("buildSearchIndex", () => {
  it("finds unlabeled authors by the same ID shown on the map in either language", async () => {
    const data = structuredClone(await loadSampleGraphData());
    const author = data.authors[0];
    if (!author) throw new Error("the fixture must contain an author");
    author.label = " \t";
    author.label_en = "";
    for (const lang of ["ru", "en"] as const) {
      const index = buildSearchIndex(data, lang, NO_PUB_DETAILS, NO_REPO_DETAILS);
      expect(index.find((hit) => hit.key === author.key)?.label).toBe(author.key);
      expect(searchHits(index, author.key).map((hit) => hit.key)).toContain(author.key);
    }
  });

  it("uses a stable repository label even for callers with an unnormalized legacy cache", async () => {
    const data = structuredClone(await loadSampleGraphData());
    const repo = data.repos[0];
    if (!repo) throw new Error("the fixture must contain a repository");
    for (const label of [true, 123, null, " \n"]) {
      Object.assign(repo, { label });
      const index = buildSearchIndex(data, "ru", NO_PUB_DETAILS, NO_REPO_DETAILS);
      expect(index.find((hit) => hit.key === repo.key)?.label).toBe(repo.key);
      expect(searchHits(index, repo.key).map((hit) => hit.key)).toContain(repo.key);
    }
  });

  it("falls back to the publication ID for malformed titles in cached details", async () => {
    const data = await loadSampleGraphData();
    const pub = data.pubs[0];
    const detail = structuredClone((await loadSamplePubDetails())[0]);
    if (!pub || !detail) throw new Error("the fixture must contain a publication and details");
    for (const label of [true, 123, null, " \n"]) {
      Object.assign(detail, { key: pub.key, label });
      const index = buildSearchIndex(data, "ru", new Map([[pub.key, detail]]), NO_REPO_DETAILS);
      expect(index.find((hit) => hit.key === pub.key)?.label).toBe(pub.key);
      expect(searchHits(index, pub.key).map((hit) => hit.key)).toContain(pub.key);
    }
  });

  it("keeps repository search working when legacy details contain a non-text URL", async () => {
    const data = await loadSampleGraphData();
    const repo = data.repos[0];
    const detail = structuredClone((await loadSampleRepoDetails())[0]);
    if (!repo || !detail) throw new Error("the fixture must contain a repository and details");
    for (const url of [true, 123, null, " \n"]) {
      Object.assign(detail, { key: repo.key, url });
      const index = buildSearchIndex(data, "ru", NO_PUB_DETAILS, new Map([[repo.key, detail]]));
      const hit = index.find((item) => item.key === repo.key);
      expect(hit?.sub).toBeNull();
      expect(searchHits(index, repo.label).map((item) => item.key)).toContain(repo.key);
    }
  });

  it("includes all entity kinds: authors, repositories, publications, departments", async () => {
    const data = await loadSampleGraphData();
    const index = buildSearchIndex(data, "ru", NO_PUB_DETAILS, NO_REPO_DETAILS);

    const total =
      data.authors.length + data.repos.length + data.pubs.length + data.departments.length;
    expect(index).toHaveLength(total);
    expect(index.some((hit) => hit.kind === "dept")).toBe(true);
  });

  it("for publications uses the real title and adds the journal to sub when pubDetails is present", async () => {
    const data = await loadSampleGraphData();
    const pubDetails = indexDetailsByKey(await loadSamplePubDetails());
    const index = buildSearchIndex(data, "ru", pubDetails, NO_REPO_DETAILS);

    for (const pub of data.pubs) {
      const hit = index.find((h) => h.kind === "pub" && h.key === pub.key);
      const detail = pubDetails.get(pub.key);
      expect(hit?.label).toBe(detail?.label);
      expect(hit?.sub).toContain(detail?.journal);
    }
  });

  it("for repositories takes the short GitHub path from repoDetails (url is no longer on RepoNode)", async () => {
    const data = await loadSampleGraphData();
    const repoDetails = indexDetailsByKey(await loadSampleRepoDetails());
    const index = buildSearchIndex(data, "ru", NO_PUB_DETAILS, repoDetails);

    for (const repo of data.repos) {
      const hit = index.find((h) => h.kind === "repo" && h.key === repo.key);
      const url = repoDetails.get(repo.key)?.url ?? "";
      expect(hit?.sub).toBe(url.replace("https://github.com/", ""));
    }
  });

  it("for a repository without an entry in repoDetails sub is null, not a crash", async () => {
    const data = await loadSampleGraphData();
    const index = buildSearchIndex(data, "ru", NO_PUB_DETAILS, NO_REPO_DETAILS);

    const hit = index.find((h) => h.kind === "repo");
    expect(hit?.sub).toBeNull();
  });
});

describe("searchHits", () => {
  it("an empty query gives an empty result list, not everything", async () => {
    const data = await loadSampleGraphData();
    const index = buildSearchIndex(data, "ru", NO_PUB_DETAILS, NO_REPO_DETAILS);
    expect(searchHits(index, "")).toEqual([]);
    expect(searchHits(index, "   ")).toEqual([]);
  });

  it("finds by a substring of label, case-insensitively", async () => {
    const data = await loadSampleGraphData();
    const index = buildSearchIndex(data, "ru", NO_PUB_DETAILS, NO_REPO_DETAILS);
    const author = data.authors[0];
    if (!author) throw new Error("the fixture must contain at least one author");

    const hits = searchHits(index, author.label.slice(0, 3).toUpperCase());
    expect(hits.some((hit) => hit.key === author.key)).toBe(true);
  });
});

describe("search by all spellings", () => {
  it("an author shown in Russian is found by Latin spelling via name_en and the variants from authors-detail", async () => {
    const data = await loadSampleGraphData();
    const authorDetails = indexDetailsByKey(await loadSampleAuthorDetails());
    const index = buildSearchIndex(data, "ru", NO_PUB_DETAILS, NO_REPO_DETAILS, authorDetails);

    for (const query of ["ivan ivanov", "ivanov ivan", "i. ivanov", "иванов иван иванович"]) {
      expect(searchHits(index, query).map((hit) => hit.key)).toContain("A1");
    }
    expect(searchHits(index, "ivan ivanov").find((hit) => hit.key === "A1")?.label).not.toContain(
      "Ivan",
    );
  });

  it("without authors-detail (public build) an author is found by the label in the other language", async () => {
    const data = await loadSampleGraphData();
    const index = buildSearchIndex(data, "ru", NO_PUB_DETAILS, NO_REPO_DETAILS);
    const [author] = data.authors;
    if (!author) throw new Error("the fixture must contain an author");
    expect(searchHits(index, author.label_en).map((hit) => hit.key)).toContain(author.key);
  });

  it("a department is found by its English name and by name variants", async () => {
    const sample = await loadSampleGraphData();
    const data = {
      ...sample,
      departments: sample.departments.map((d) =>
        d.id === 0 ? { ...d, name_variants: ["ИПС"] } : d,
      ),
    };
    const index = buildSearchIndex(data, "ru", NO_PUB_DETAILS, NO_REPO_DETAILS);
    const deptKey = deptHitKey(0);
    expect(searchHits(index, "applied systems").map((hit) => hit.key)).toContain(deptKey);
    expect(searchHits(index, "ипс").map((hit) => hit.key)).toContain(deptKey);
  });
});
