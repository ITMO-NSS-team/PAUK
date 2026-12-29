import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AuthorDetail, PubDetail, RepoDetail } from "../src/contracts/graph";
import { indexDetailsByKey, mergeDetailsInto } from "../src/core/data";
import { Store, type AppState } from "../src/core/state";
import { mountPanel, renderPanelList } from "../src/features/panels";
import {
  loadSampleAuthorDetails,
  loadSampleGraphData,
  loadSamplePubDetails,
  loadSampleRepoDetails,
} from "./fixtures";

const NO_PUB_DETAILS = new Map<string, PubDetail>();
const NO_AUTHOR_DETAILS = new Map<string, AuthorDetail>();
const NO_REPO_DETAILS = new Map<string, RepoDetail>();

it("mixed connection lists use node shapes and expand with the card disclosure", () => {
  const select = vi.fn();
  const list = renderPanelList(
    {
      kind: "list",
      nodeKind: "mixed",
      items: (["author", "pub", "repo", "author"] as const).map((nodeKind, i) => ({
        kind: "ref",
        selection: { kind: "node", key: String(i) },
        label: `Node ${i}`,
        meta: "Connection",
        nodeKind,
      })),
    },
    "en",
    select,
  );
  const toggle = list.querySelector<HTMLButtonElement>(".panel-list__more");
  const shapes = () =>
    [...list.querySelectorAll("li[data-node-kind]")].map((el) => el.getAttribute("data-node-kind"));
  expect(shapes()).toEqual(["author", "pub", "repo"]);
  expect(toggle?.textContent).toBe("Show more");
  toggle?.click();
  expect(shapes()).toEqual(["author", "pub", "repo", "author"]);
  expect(toggle?.getAttribute("aria-expanded")).toBe("true");
  list.querySelectorAll<HTMLButtonElement>(".panel-entity-ref")[3]?.click();
  expect(select).toHaveBeenCalledWith({ kind: "node", key: "3" });
  toggle?.click();
  expect(shapes()).toEqual(["author", "pub", "repo"]);
});

function initialState(overrides: Partial<AppState> = {}): AppState {
  return {
    screen: "app",
    tab: 1,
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
      showIsolatedAuthors: true,
      edgeZoomThreshold: 0.4,
      showRegions: { 1: false, 2: false, 3: false },
      regionZoomThreshold: 0.25,
      regionMinNodes: 10,
    },
    ...overrides,
  };
}

describe("mountPanel", () => {
  let panel: HTMLElement;

  beforeEach(() => {
    panel = document.createElement("div");
    panel.id = "panel";
    document.body.appendChild(panel);
    return () => panel.remove();
  });

  it("shows a selectable similarity candidate with its score", async () => {
    const data = await loadSampleGraphData();
    const details = indexDetailsByKey(await loadSampleRepoDetails());
    const detail = details.get("R1");
    if (!detail) throw new Error("missing R1");
    detail.similar_repos = [{ key: "R2", score: 0.71234 }];
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "R1" },
    });
    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, details);
    expect(panel.textContent).toContain("Возможно похожие по описанию");
    expect(panel.textContent).toContain("0.712");
    const target = data.repos.find((repo) => repo.key === "R2");
    expect(panel.textContent).toContain(target?.label);
    const button = [...panel.querySelectorAll<HTMLButtonElement>("button.panel-entity-ref")].find(
      (item) => item.textContent === target?.label,
    );
    expect(button).toBeDefined();
    button?.click();
    expect(store.get().selection).toEqual({ kind: "node", key: "R2" });
  });

  it("shows the repository key when a candidate has no label", async () => {
    const data = await loadSampleGraphData();
    const target = data.repos.find((repo) => repo.key === "R2");
    if (!target) throw new Error("missing R2");
    target.label = "";
    const details = indexDetailsByKey(await loadSampleRepoDetails());
    const detail = details.get("R1");
    if (!detail) throw new Error("missing R1");
    detail.similar_repos = [{ key: "R2", score: 0.819 }];
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "R1" },
    });
    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, details);
    expect(
      [...panel.querySelectorAll<HTMLButtonElement>("button.panel-entity-ref")].some(
        (button) => button.textContent === "R2",
      ),
    ).toBe(true);
  });

  it("explains a semantic repository edge and its raw cosine", async () => {
    const data = await loadSampleGraphData();
    data.repo_edges.push({ s: "R1", t: "R2", w: 0.35, via: ["semantic"], semantic_score: 0.7012 });
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "edge", s: "R2", t: "R1", w: 0.35 },
    });
    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);
    expect(panel.textContent).toContain("сходство описаний");
    expect(panel.textContent).toContain("0.701");
  });

  it("stops showing progress when the loaded file lacks the selected author", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState({ selection: { kind: "node", key: "A1" } }));
    const unmount = mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS, {
      author: { status: "loaded", load: vi.fn() },
    });
    expect(panel.querySelector(".loading-indicator")).toBeNull();
    expect(panel.textContent).toContain("Подробности недоступны.");
    unmount();
  });

  it("replaces the loading spinner with an error and retry for failed author details", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState({ selection: { kind: "node", key: "A1" } }));
    const load = vi.fn().mockResolvedValue(undefined);
    const unmount = mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS, {
      author: { status: "failed", load },
    });
    expect(panel.querySelector(".loading-indicator")).toBeNull();
    expect(panel.textContent).toContain("Не удалось загрузить подробности.");
    const retry = [...panel.querySelectorAll("button")].find(
      (button) => button.textContent === "Повторить",
    );
    retry?.click();
    expect(load).toHaveBeenCalledOnce();
    unmount();
  });

  it('the "Обзор" of the authors tab shows author/department counts, average publications, field completeness, and LOADING while detail is empty', async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState({ tab: 1 }));
    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.hidden).toBe(false);
    expect(panel.querySelector("h3")?.textContent).toBe("Обзор");
    expect(panel.textContent).toContain(String(data.authors.length));
    expect(panel.textContent).toContain(String(data.departments.length));
    const avgPubs = data.authors.reduce((sum, a) => sum + a.pubs_count, 0) / data.authors.length;
    expect(panel.textContent).toContain(avgPubs.toFixed(1));
    expect(panel.querySelectorAll(".loading-indicator").length).toBeGreaterThan(0);
  });

  it('the "Обзор" of the authors tab counts all authors, split into ITMO/external, even when externals are hidden by the filter', async () => {
    const sample = await loadSampleGraphData();
    const data = {
      ...sample,
      authors: sample.authors.map((a, i) => (i === 0 ? { ...a, is_itmo: false } : a)),
    };
    const store = new Store<AppState>(initialState({ tab: 1 }));
    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    const rows = [...panel.querySelectorAll("dt")].map((dt) => [
      dt.textContent,
      dt.nextElementSibling?.textContent,
    ]);
    expect(rows).toContainEqual(["Авторов", String(data.authors.length)]);
    expect(rows).toContainEqual(["Из ИТМО", String(data.authors.length - 1)]);
    expect(rows).toContainEqual(["Внешних", "1"]);
  });

  it('the "Обзор" of the repositories tab shows the repository count and the share with README/license', async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState({ tab: 2 }));
    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.textContent).toContain(String(data.repos.length));
    expect(panel.querySelectorAll(".loading-indicator").length).toBeGreaterThan(0);
  });

  it('the "Обзор" of the publications tab shows the publication count and the share with a known year/DOI/abstract', async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState({ tab: 3 }));
    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.textContent).toContain(String(data.pubs.length));
    const withKnownYear = data.pubs.filter((p) => p.year !== null).length;
    const knownYearPercent = Math.round((withKnownYear / data.pubs.length) * 100);
    expect(panel.textContent).toContain(`${knownYearPercent}%`); // known year counts at once, without pubDetails
    expect(panel.querySelectorAll(".loading-indicator").length).toBeGreaterThan(0); // DOI/abstract wait for pubDetails
  });

  it('the "Обзор" of the authors tab has an "Авторы по департаментам" chart, not a top of individual authors', async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState({ tab: 1 }));
    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    const chart = panel.querySelector(".panel-chart");
    if (!chart) throw new Error('the "Обзор" card must contain a chart');
    expect(chart.querySelector("h4")?.textContent).toBe("Авторы по департаментам");
    // Fixture: A1/A2/A6 dept 0, A3/A4/A8 dept 1, A5/A7 dept 2.
    const rows = [...chart.querySelectorAll(".chart-bar-row")];
    expect(rows).toHaveLength(3);
    const byLabel = new Map(
      rows.map((row) => [
        row.querySelector(".chart-bar-row__label")?.textContent,
        row.querySelector(".chart-bar-row__value")?.textContent,
      ]),
    );
    expect(byLabel.get("Институт прикладных систем")).toBe("3");
    expect(byLabel.get("Лаборатория анализа данных")).toBe("3");
    expect(byLabel.get("Центр робототехники")).toBe("2");
  });

  it('the "Обзор" of the publications tab has a "Публикации по годам" chart in chronological order, without publications of unknown year', async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState({ tab: 3 }));
    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    const chart = panel.querySelector(".panel-chart");
    if (!chart) throw new Error('the "Обзор" card must contain a chart');
    expect(chart.querySelector("h4")?.textContent).toBe("Публикации по годам");
    // Fixture: 2021x1, 2022x1, 2023x1, 2024x2 (P1, P6); P2 has no year and is left out.
    const labels = [...chart.querySelectorAll(".chart-bar-row__label")].map((el) => el.textContent);
    expect(labels).toEqual(["2021", "2022", "2023", "2024"]);
    const values = [...chart.querySelectorAll(".chart-bar-row__value")].map((el) => el.textContent);
    expect(values).toEqual(["1", "1", "1", "2"]);
  });

  it('the "Обзор" of the repositories tab has a "Репозитории по звёздам" chart in buckets, not a top of individual repositories', async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState({ tab: 2 }));
    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    const chart = panel.querySelector(".panel-chart");
    if (!chart) throw new Error('the "Обзор" card must contain a chart');
    expect(chart.querySelector("h4")?.textContent).toBe("Репозитории по звёздам");
    // Fixture: R4=3, R2=7 -> "1–9" (2); R3=15, R5=21, R1=42 -> "10–99" (3); other buckets empty.
    const byLabel = new Map(
      [...chart.querySelectorAll(".chart-bar-row")].map((row) => [
        row.querySelector(".chart-bar-row__label")?.textContent,
        row.querySelector(".chart-bar-row__value")?.textContent,
      ]),
    );
    expect(byLabel.get("0")).toBe("0");
    expect(byLabel.get("1–9")).toBe("2");
    expect(byLabel.get("10–99")).toBe("3");
    expect(byLabel.get("100–999")).toBe("0");
    expect(byLabel.get("1000+")).toBe("0");
    expect(chart.querySelector("button.panel-entity-ref")).toBeNull();
  });

  it("shows a node card with author-specific fields", async () => {
    const data = await loadSampleGraphData();
    const author = data.authors[0];
    if (!author) throw new Error("the fixture must contain at least one author");
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: author.key },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.hidden).toBe(false);
    expect(panel.querySelector("h3")?.textContent).toBe(author.label);
    expect(panel.textContent).toContain(String(author.pubs_count));
  });

  it('the author card shows the "Автор" badge and the "← Обзор" button', async () => {
    const data = await loadSampleGraphData();
    const author = data.authors[0];
    if (!author) throw new Error("the fixture must contain at least one author");
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: author.key },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.querySelector(".panel-kind")?.textContent).toBe("Автор");
    expect(panel.querySelector(".panel-back")?.textContent).toBe("← Обзор");
  });

  it("after the detail merge the author card shows the name in the SECOND language under the title (smaller, grey)", async () => {
    const data = await loadSampleGraphData();
    const authorDetails = indexDetailsByKey(await loadSampleAuthorDetails());
    const store = new Store<AppState>({
      ...initialState({ lang: "ru" }),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, authorDetails, NO_REPO_DETAILS);

    expect(panel.querySelector("h3")?.textContent).toBe("Иванов Иван Иванович");
    expect(panel.querySelector(".panel-card__subtitle")?.textContent).toBe("Ivan Ivanov");

    store.set({ lang: "en" });
    expect(panel.querySelector("h3")?.textContent).toBe("Ivan Ivanov");
    expect(panel.querySelector(".panel-card__subtitle")?.textContent).toBe("Иванов Иван Иванович");
  });

  it("the second-language name sits in the header right under the title, not in a separate block after it", async () => {
    const data = await loadSampleGraphData();
    const authorDetails = indexDetailsByKey(await loadSampleAuthorDetails());
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, authorDetails, NO_REPO_DETAILS);

    const titles = panel.querySelector(".panel-card__head .panel-card__titles");
    expect(titles?.children[0]?.tagName).toBe("H3");
    expect(titles?.children[1]?.className).toBe("panel-card__subtitle");
  });

  it('the author card is split into "Общее", "Приватное" and "Служебное"', async () => {
    const data = await loadSampleGraphData();
    const authorDetails = indexDetailsByKey(await loadSampleAuthorDetails());
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, authorDetails, NO_REPO_DETAILS);

    const sections = new Map(
      [...panel.querySelectorAll(".panel-section")].map((section) => [
        section.querySelector(".panel-section__title")?.textContent,
        section,
      ]),
    );
    expect([...sections.keys()]).toEqual(["Связи автора", "Общее", "Приватное", "Служебное"]);

    const general = sections.get("Общее");
    expect(general?.textContent).toContain("Департамент");
    expect(general?.querySelector("a[href='https://openalex.org/A5000000001']")).not.toBeNull();
    expect(sections.get("Связи автора")?.querySelectorAll("[data-node-kind]")).toHaveLength(3);

    const privateSection = sections.get("Приватное");
    expect(privateSection?.querySelector("a[href='mailto:ivanov@example.edu']")).not.toBeNull();
    expect(
      privateSection?.querySelector("a[href='https://orcid.org/0000-0001-2345-6789']"),
    ).not.toBeNull();
    expect(privateSection?.textContent).toContain("к.т.н.");

    const service = sections.get("Служебное");
    expect(service?.textContent).toContain("Ключ");
    expect(service?.textContent).toContain("A1");
    // created_at "2026-08-14T10:23:45.123Z" as an ru-RU date, not the raw ISO string.
    expect(service?.textContent).toContain("14.08.2026");
    expect(service?.textContent).not.toContain("T10:23");
  });

  it('until authors-detail arrives, the loading indicator sits in "Приватное", while the service key/type are visible at once', async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    const titles = [...panel.querySelectorAll(".panel-section__title")].map((el) => el.textContent);
    expect(titles).toEqual(["Связи автора", "Общее", "Приватное", "Служебное"]);
    const privateSection = panel.querySelectorAll(".panel-section")[2];
    expect(privateSection?.querySelector(".loading-indicator")).not.toBeNull();
    expect(panel.querySelectorAll(".panel-section")[3]?.textContent).toContain("A1");
  });

  it("affiliations with the same name are merged into one item: ROR link, year range and sources", async () => {
    const data = await loadSampleGraphData();
    const authorDetails = indexDetailsByKey(await loadSampleAuthorDetails());
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, authorDetails, NO_REPO_DETAILS);

    const dt = [...panel.querySelectorAll("dt")].find((el) => el.textContent === "Аффилиации");
    const items = [...(dt?.nextElementSibling?.querySelectorAll("li") ?? [])];
    expect(items.map((li) => li.textContent)).toEqual([
      "Sample University 2021–2024 · OpenAlex, ORCID",
      "Other Institute OpenAlex",
    ]);
    expect(items[0]?.querySelector("a")?.getAttribute("href")).toBe("https://ror.org/0sample01");
    expect(items[1]?.querySelector("a")).toBeNull();
    expect(items[1]?.querySelector(".panel-list__meta")?.textContent).toBe("OpenAlex");
  });

  it('an author\'s publications go one per line, with the author position and an "автор для переписки" mark', async () => {
    const data = await loadSampleGraphData();
    const authorDetails = indexDetailsByKey(await loadSampleAuthorDetails());
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, authorDetails, NO_REPO_DETAILS);

    const dt = [...panel.querySelectorAll("dt")].find((el) => el.textContent === "Публикации");
    expect(dt?.classList.contains("panel-row--block")).toBe(true);
    const byPub = new Map(
      [...(dt?.nextElementSibling?.querySelectorAll("li") ?? [])].map((li) => [
        li.querySelector("button.panel-entity-ref")?.textContent,
        li.querySelector(".panel-list__meta")?.textContent ?? null,
      ]),
    );
    expect(byPub.get("P1")).toBe("1-й автор · автор для переписки");
    expect(byPub.get("P2")).toBe("3-й автор");
    expect(byPub.get("P5")).toBeNull();
  });

  it("the author card does not crash on an authors-detail.json generated before pub_roles/created_at/updated_at appeared", async () => {
    const data = await loadSampleGraphData();
    const [a1] = await loadSampleAuthorDetails();
    if (!a1) throw new Error("the fixture must contain author A1");
    const staleA1: AuthorDetail = { ...a1 };
    delete staleA1.pub_roles;
    delete staleA1.created_at;
    delete staleA1.updated_at;
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, indexDetailsByKey([staleA1]), NO_REPO_DETAILS);

    expect(panel.querySelector("h3")?.textContent).toBe("Иванов Иван Иванович");
    const pubsDt = [...panel.querySelectorAll("dt")].find((el) => el.textContent === "Публикации");
    const pubsList = pubsDt?.nextElementSibling;
    expect(pubsList?.textContent).toContain("P1");
    expect(pubsList?.querySelector(".panel-list__meta")).toBeNull();
    expect(panel.textContent).not.toContain("Создан");
  });

  it("public cards show the full author name from details and omit service for every node type", async () => {
    const data = await loadSampleGraphData();
    const publicA1: AuthorDetail = {
      key: "A1",
      name_ru: "Иванов Иван Иванович",
      pub_roles: { P1: { position: 1, corresponding: true } },
    };
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });

    vi.stubEnv("MODE", "public");
    try {
      mountPanel(store, data, NO_PUB_DETAILS, indexDetailsByKey([publicA1]), NO_REPO_DETAILS);

      expect(panel.querySelector("h3")?.textContent).toBe("Иванов Иван Иванович");
      const titles = () =>
        [...panel.querySelectorAll(".panel-section__title")].map((el) => el.textContent);
      expect(titles()).toEqual(["Связи автора", "Общее"]);
      expect(panel.querySelector(".loading-indicator")).toBeNull();
      expect(panel.textContent).toContain("автор для переписки");
      for (const key of ["P1", "R1"]) {
        store.set({ selection: { kind: "node", key } });
        expect(titles()).toEqual(["Общее"]);
      }
      store.set({ selection: { kind: "node", key: "P1" } });
      expect(panel.textContent).toContain("Иванов И.И.");
      expect(panel.textContent).not.toContain("Иванов Иван Иванович");
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it("the authors overview drops the ORCID/GitHub/email shares when detail has no such fields (public build)", async () => {
    const data = await loadSampleGraphData();
    const publicDetails = data.authors.map((author): AuthorDetail => ({
      key: author.key,
      pub_roles: {},
    }));
    const store = new Store<AppState>(initialState({ tab: 1 }));

    mountPanel(store, data, NO_PUB_DETAILS, indexDetailsByKey(publicDetails), NO_REPO_DETAILS);

    const labels = [...panel.querySelectorAll("dt")].map((el) => el.textContent);
    expect(labels).not.toContain("ORCID");
    expect(labels).not.toContain("Email");
  });

  it("long list: shows three items, expands above the toggle and collapses back", async () => {
    const data = await loadSampleGraphData();
    const [a1] = await loadSampleAuthorDetails();
    if (!a1) throw new Error("the fixture must contain author A1");
    const variants = Array.from({ length: 50 }, (_, i) => `Variant ${i + 1}`);
    const authorDetails = indexDetailsByKey([
      { ...a1, name_variants: { openalex: variants, orcid: [] } },
    ]);
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, authorDetails, NO_REPO_DETAILS);

    const dt = [...panel.querySelectorAll("dt")].find(
      (el) => el.textContent === "Варианты написания (OpenAlex)",
    );
    const list = dt?.nextElementSibling?.querySelector(".panel-list");
    const buttons = () => [
      ...(list?.querySelectorAll<HTMLButtonElement>(".panel-list__more") ?? []),
    ];
    const labels = () => buttons().map((b) => b.textContent);
    const count = () => list?.querySelectorAll("li:not(.panel-list__toggle)").length;

    expect(count()).toBe(3);
    expect(labels()).toEqual(["Показать еще"]);

    buttons()[0]?.click();
    expect(list?.lastElementChild?.contains(buttons()[0] ?? null)).toBe(true);
    expect(count()).toBe(50);
    expect(labels()).toEqual(["Свернуть"]);

    buttons()[0]?.click();
    expect(count()).toBe(3);
    expect(labels()).toEqual(["Показать еще"]);
  });

  it("an author card WITHOUT merged detail (only the short node label) shows no subtitle", async () => {
    const data = await loadSampleGraphData();
    const author = data.authors[0];
    if (!author) throw new Error("the fixture must contain at least one author");
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: author.key },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.querySelector(".panel-card__subtitle")).toBeNull();
  });

  it('clicking "← Обзор" clears selection and returns the "Обзор" card', async () => {
    const data = await loadSampleGraphData();
    const author = data.authors[0];
    if (!author) throw new Error("the fixture must contain at least one author");
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: author.key },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);
    const back = panel.querySelector<HTMLButtonElement>(".panel-back");
    if (!back) throw new Error('the author card must have a "← Обзор" button');

    back.click();

    expect(store.get().selection).toBeNull();
    expect(panel.querySelector("h3")?.textContent).toBe("Обзор");
  });

  it('the "Обзор" shows the current tab badge but NOT the "← Обзор" button, there is nowhere to go back to', async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState());

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.querySelector(".panel-kind")?.textContent).toBe("Авторы");
    expect(panel.querySelector(".panel-back")).toBeNull();
  });

  it("the author card shows their publications and top coauthors by descending weight", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.textContent).toContain("P1");
    expect(panel.textContent).toContain("P2");
    expect(panel.textContent).toContain("P5");

    const text = panel.textContent ?? "";
    const coauthorsRow = text.indexOf("Топ соавторов");
    expect(coauthorsRow).toBeGreaterThan(-1);
    expect(text.indexOf("Петрова А.С.")).toBeGreaterThan(coauthorsRow);
    expect(text.indexOf("Петрова А.С.")).toBeLessThan(text.indexOf("Сидоров П."));
  });

  it("clicking a coauthor in the author card makes them the new selection, 'following links' in one click", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    const coauthorButton = [...panel.querySelectorAll("button.panel-entity-ref")].find(
      (button) => button.textContent === "Петрова А.С.",
    ) as HTMLButtonElement | undefined;
    if (!coauthorButton)
      throw new Error("the link button for coauthor A2 (Петрова А.С.) must be in the card");

    coauthorButton.click();

    expect(store.get().selection).toEqual({ kind: "node", key: "A2" });
    expect(store.get().tab).toBe(1);
  });

  it("clicking a publication in the author card makes it the new selection AND switches the tab to 'Публикации'", async () => {
    // Regression: a pub is another kind than the current (authors) tab. Without
    // switching the tab the camera cannot find P1 in the graph.
    const data = await loadSampleGraphData();
    const store = new Store<AppState>({
      ...initialState({ tab: 1 }),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    const pubButton = [...panel.querySelectorAll("button.panel-entity-ref")].find(
      (button) => button.textContent === "P1",
    ) as HTMLButtonElement | undefined;
    if (!pubButton) throw new Error("the link button for publication P1 must be in the card");

    pubButton.click();

    expect(store.get().selection).toEqual({ kind: "node", key: "P1" });
    expect(store.get().tab).toBe(3);
  });

  it("external links (GitHub/ORCID) stay <a>, not buttons, they open in a new tab instead of changing selection", async () => {
    const data = await loadSampleGraphData();
    const authorDetails = indexDetailsByKey(await loadSampleAuthorDetails());
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, authorDetails, NO_REPO_DETAILS);

    const githubLink = panel.querySelector("a[href='https://github.com/ivanov-ii']");
    expect(githubLink?.tagName).toBe("A");
    expect(githubLink?.getAttribute("target")).toBe("_blank");
  });

  it("the author card shows GitHub, ORCID and academic degree when they are filled in", async () => {
    const data = await loadSampleGraphData();
    const authorDetails = indexDetailsByKey(await loadSampleAuthorDetails());
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, authorDetails, NO_REPO_DETAILS);

    expect(panel.textContent).toContain("к.т.н.");

    const githubLink = panel.querySelector(
      "a[href='https://github.com/ivanov-ii']",
    ) as HTMLAnchorElement | null;
    expect(githubLink?.textContent).toBe("ivanov-ii");

    const orcidLink = panel.querySelector(
      "a[href='https://orcid.org/0000-0001-2345-6789']",
    ) as HTMLAnchorElement | null;
    expect(orcidLink?.textContent).toBe("0000-0001-2345-6789");
  });

  it("the author card shows OpenAlex/Google Scholar/email/affiliations when they are filled in", async () => {
    const data = await loadSampleGraphData();
    const authorDetails = indexDetailsByKey(await loadSampleAuthorDetails());
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, authorDetails, NO_REPO_DETAILS);

    const openalexLink = panel.querySelector(
      "a[href='https://openalex.org/A5000000001']",
    ) as HTMLAnchorElement | null;
    expect(openalexLink?.textContent).toBe("A5000000001");

    const scholarLink = panel.querySelector(
      "a[href='https://scholar.google.com/citations?user=sample1']",
    ) as HTMLAnchorElement | null;
    expect(scholarLink?.textContent).toBe("Google Scholar");

    const mailLinks = [...panel.querySelectorAll("a[href^='mailto:']")] as HTMLAnchorElement[];
    expect(mailLinks.map((a) => a.textContent)).toEqual(["ivanov@example.edu"]);

    expect(panel.textContent).toContain("Sample University");
  });

  it("does not show GitHub/ORCID/degree rows for an author without those fields", async () => {
    const data = await loadSampleGraphData();
    const authorDetails = indexDetailsByKey(await loadSampleAuthorDetails());
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A2" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, authorDetails, NO_REPO_DETAILS);

    expect(panel.querySelector("a[href^='https://github.com/']")).toBeNull();
    expect(panel.querySelector("a[href^='https://orcid.org/']")).toBeNull();
    expect(panel.querySelector(".loading-indicator")).toBeNull();
  });

  it("the author card shows their repositories (repo_author_edges)", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    const r1 = data.repos.find((repo) => repo.key === "R1");
    if (!r1) throw new Error("the fixture must contain repository R1");
    expect(panel.textContent).toContain(r1.label);
  });

  it("does not show the repositories row for an author with no repo_author_edges", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A2" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.textContent).not.toContain("Репозитории");
  });

  it("the author card shows name variants separately per source (OpenAlex/ORCID) when present", async () => {
    const data = await loadSampleGraphData();
    const authorDetails = indexDetailsByKey(await loadSampleAuthorDetails());
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, authorDetails, NO_REPO_DETAILS);

    expect(panel.textContent).toContain("Варианты написания (OpenAlex)");
    expect(panel.textContent).toContain("Ivanov Ivan");
    expect(panel.textContent).toContain("Варианты написания (ORCID)");
    expect(panel.textContent).toContain("I. Ivanov");
  });

  it("does not show name variant rows for an author with no name_variants from any source", async () => {
    const data = await loadSampleGraphData();
    const authorDetails = indexDetailsByKey(await loadSampleAuthorDetails());
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A2" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, authorDetails, NO_REPO_DETAILS);

    expect(panel.textContent).not.toContain("Варианты написания");
  });

  it("the author card title is the full name (name_ru/name_en) in the current language as soon as detail arrives", async () => {
    const data = await loadSampleGraphData();
    const authorDetails = indexDetailsByKey(await loadSampleAuthorDetails());
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, authorDetails, NO_REPO_DETAILS);
    expect(panel.querySelector("h3")?.textContent).toBe("Иванов Иван Иванович");

    store.set({ lang: "en" });
    expect(panel.querySelector("h3")?.textContent).toBe("Ivan Ivanov");
  });

  it("the author card title uses the map label until detail arrives", async () => {
    const data = await loadSampleGraphData();
    const author = data.authors.find((a) => a.key === "A1");
    if (!author) throw new Error("the fixture must contain author A1");
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.querySelector("h3")?.textContent).toBe(author.label);
  });

  it("the author card title uses the map label if the full name is empty, even when detail has already arrived", async () => {
    const data = await loadSampleGraphData();
    const authorDetails = indexDetailsByKey(await loadSampleAuthorDetails());
    const author2 = data.authors.find((a) => a.key === "A2");
    if (!author2) throw new Error("the fixture must contain author A2");
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A2" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, authorDetails, NO_REPO_DETAILS);

    expect(panel.querySelector("h3")?.textContent).toBe(author2.label);
  });

  it("the repository card shows contributors with their role and the repository's publications", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "R1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.textContent).toContain("Участники");
    expect(panel.textContent).toContain("Иванов И.И. (maintainer)");
    expect(panel.textContent).toContain("P1");
    for (const label of ["Участники", "Публикации"]) {
      const dt = [...panel.querySelectorAll("dt")].find((el) => el.textContent === label);
      expect(dt?.nextElementSibling?.querySelector(".panel-list")).not.toBeNull();
    }
  });

  describe("implementation rate of a publication-repository pair", () => {
    afterEach(() => {
      vi.unstubAllGlobals();
    });

    it("first what it is built from, then the percentage, in the repository and publication cards", async () => {
      const data = await loadSampleGraphData();
      const rates = [{ pub: "P1", repo: "R1", implemented: 32, total: 57, pct: 56 }];
      vi.stubGlobal(
        "fetch",
        vi.fn((url: string) =>
          Promise.resolve(
            url.includes("implementation-rates")
              ? new Response(JSON.stringify(rates))
              : new Response(null, { status: 404 }),
          ),
        ),
      );
      const store = new Store<AppState>({
        ...initialState(),
        selection: { kind: "node", key: "R1" },
      });
      mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);
      await vi.waitFor(() => expect(panel.textContent).toContain("реализовано 32/57 · 56%"));

      store.set({ selection: { kind: "node", key: "P1" } });
      expect(panel.textContent).toContain("реализовано 32/57 · 56%");
    });
  });

  describe("OSA report of a repository", () => {
    afterEach(() => {
      vi.unstubAllGlobals();
    });

    it("links the report in the interface language by key, without waiting for repos-detail, and hides it in a language it lacks", async () => {
      const data = await loadSampleGraphData();
      vi.stubGlobal(
        "fetch",
        vi.fn((url: string) =>
          Promise.resolve(
            url.includes("reports/index.json")
              ? new Response(JSON.stringify({ en: ["R1"] }))
              : new Response(null, { status: 404 }),
          ),
        ),
      );
      const store = new Store<AppState>({
        ...initialState({ lang: "en" }),
        selection: { kind: "node", key: "R1" },
      });
      mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);
      await vi.waitFor(() =>
        expect(panel.querySelector("a[href='/reports/en/R1.pdf']")?.textContent).toBe("PDF"),
      );

      store.set({ lang: "ru" });
      expect(panel.querySelector("a[href$='.pdf']")).toBeNull();
    });
  });

  it("shows directed versions and readable buckets on both publication cards", async () => {
    const data = {
      ...(await loadSampleGraphData()),
      version_edges: [{ s: "P2", t: "P1", bucket: "PREPRINT_PUBLISHED" }],
    };
    const pubDetails = new Map<string, PubDetail>();
    const store = new Store<AppState>(initialState({ tab: 3, selection: { kind: "node", key: "P2" } }));
    mountPanel(store, data, pubDetails, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);
    const row = (label: string) => [...panel.querySelectorAll("dt")].find((dt) => dt.textContent === label)?.nextElementSibling;
    expect(row("Является версией")?.textContent).toContain("P1");
    expect(row("Является версией")?.textContent).toContain("Препринт и опубликованная статья");
    expect(row("Связанные версии")).toBeUndefined();
    expect(panel.textContent).not.toContain("PREPRINT_PUBLISHED");

    mergeDetailsInto(pubDetails, await loadSamplePubDetails());
    store.notify();
    expect(row("Является версией")?.textContent).toContain(pubDetails.get("P1")?.label);
    row("Является версией")?.querySelector<HTMLButtonElement>("button.panel-entity-ref")?.click();
    expect(store.get().selection).toEqual({ kind: "node", key: "P1" });
    expect(store.get().tab).toBe(3);
    expect(row("Является версией")).toBeUndefined();
    expect(row("Связанные версии")?.textContent).toContain("Препринт и опубликованная статья");

    store.set({ lang: "en" });
    expect(row("Related versions")?.textContent).toContain("Preprint and published article");
    row("Related versions")?.querySelector<HTMLButtonElement>("button.panel-entity-ref")?.click();
    expect(store.get().selection).toEqual({ kind: "node", key: "P2" });
    expect(row("Version of")?.textContent).toContain("Preprint and published article");
  });

  it("groups multiple incoming and outgoing versions with their own categories", async () => {
    const sample = await loadSampleGraphData();
    const node = sample.pubs[0];
    if (!node) throw new Error("the fixture has no publications");
    const data = {
      ...sample,
      pubs: [...sample.pubs, { ...node, key: "P3" }],
      version_edges: [
        { s: "P1", t: "P2", bucket: "RU_EN_TRANSLATION" },
        { s: "P3", t: "P1", bucket: "DOI_SIBLING" },
        { s: "P1", t: "P2", bucket: "RU_EN_TRANSLATION" },
      ],
    };
    const store = new Store<AppState>(initialState({ tab: 3, selection: { kind: "node", key: "P1" } }));
    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);
    const row = (label: string) => [...panel.querySelectorAll("dt")].find((dt) => dt.textContent === label)?.nextElementSibling;
    expect(row("Является версией")?.textContent).toContain("Русская и английская версии");
    expect(row("Связанные версии")?.textContent).toContain("Редакции публикации со связанными DOI");
    expect(row("Является версией")?.querySelectorAll("button.panel-entity-ref")).toHaveLength(1);
  });

  it("keeps old version edges readable and does not treat the legacy versions ledger as graph links", async () => {
    const sample = await loadSampleGraphData();
    const pubDetails = indexDetailsByKey((await loadSamplePubDetails()).map((detail) => ({
      ...detail, versions: [{ id: "legacy-only", title: "Legacy ledger entry" }],
    })));
    const store = new Store<AppState>(initialState({ tab: 3, selection: { kind: "node", key: "P1" } }));
    const data = { ...sample, version_edges: [{ s: "P2", t: "P1" }] };
    mountPanel(store, data, pubDetails, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);
    expect(panel.textContent).toContain("Тип версии не указан");
    expect(panel.textContent).not.toContain("Legacy ledger entry");
    store.set({ selection: { kind: "node", key: "P2" }, lang: "en" });
    expect(panel.textContent).toContain("Version type not specified");
  });

  describe("publication videos", () => {
    afterEach(() => {
      vi.unstubAllGlobals();
    });

    it("links an indexed video before pub details load and hides it on other cards", async () => {
      const data = await loadSampleGraphData();
      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: string) =>
          url === "/videos/index.json"
            ? new Response(JSON.stringify(["P1", "R1"]))
            : new Response(null, { status: 404 }),
        ),
      );
      const store = new Store<AppState>(
        initialState({ selection: { kind: "node", key: "P1" } }),
      );
      const unmount = mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);
      const video = () => panel.querySelector<HTMLAnchorElement>("a[href$='.mp4']");
      await vi.waitFor(() => expect(video()?.textContent).toBe("Смотреть видео"));
      expect(video()?.getAttribute("href")).toBe("/videos/P1.mp4");
      expect(video()?.target).toBe("_blank");

      store.set({ lang: "en" });
      expect(video()?.textContent).toBe("Watch video");

      store.set({ selection: { kind: "node", key: "P2" } });
      expect(video()).toBeNull();
      store.set({ selection: { kind: "node", key: "R1" } });
      expect(video()).toBeNull();
      unmount();
    });
  });

  it('a long abstract shows the first N words and "Показать еще"; a click expands it fully, another click collapses it again', async () => {
    const data = await loadSampleGraphData();
    const [detail] = await loadSamplePubDetails();
    if (!detail) throw new Error("the fixture has no publication details");
    const words = Array.from({ length: 80 }, (_, i) => `w${i + 1}`);
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: detail.key },
    });
    mountPanel(
      store,
      data,
      indexDetailsByKey([{ ...detail, abstract: words.join(" ") }]),
      NO_AUTHOR_DETAILS,
      NO_REPO_DETAILS,
    );

    const dd = [...panel.querySelectorAll("dt")].find(
      (el) => el.textContent === "Аннотация",
    )?.nextElementSibling;
    const toggle = () => dd?.querySelector<HTMLButtonElement>(".panel-list__more");
    expect(dd?.textContent).toContain("w50…");
    expect(dd?.textContent).not.toContain("w51");
    expect(toggle()?.textContent).toBe("Показать еще");

    toggle()?.click();
    expect(dd?.textContent).toContain("w80");
    expect(toggle()?.textContent).toBe("Свернуть");

    toggle()?.click();
    expect(dd?.textContent).not.toContain("w51");
  });

  it("a short abstract is shown in full and without a button", async () => {
    const data = await loadSampleGraphData();
    const [detail] = await loadSamplePubDetails();
    if (!detail) throw new Error("the fixture has no publication details");
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: detail.key },
    });
    mountPanel(
      store,
      data,
      indexDetailsByKey([{ ...detail, abstract: "Short abstract." }]),
      NO_AUTHOR_DETAILS,
      NO_REPO_DETAILS,
    );

    const dd = [...panel.querySelectorAll("dt")].find(
      (el) => el.textContent === "Аннотация",
    )?.nextElementSibling;
    expect(dd?.textContent).toBe("Short abstract.");
    expect(dd?.querySelector(".panel-list__more")).toBeNull();
  });

  it("the repository card links to GitHub, the organization group card links to the organization profile", async () => {
    const data = await loadSampleGraphData();
    const [dept] = data.departments;
    if (!dept) throw new Error("the fixture has no departments");
    const org = {
      ...dept,
      id: 99,
      kind: "org" as const,
      name: "example-org",
      name_en: "example-org",
    };
    const field = { ...dept, id: 98, kind: "field" as const, name: "Physics", name_en: "Physics" };
    const repoDetails = indexDetailsByKey(await loadSampleRepoDetails());
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "R1" },
    });
    mountPanel(
      store,
      { ...data, repo_groups: [org, field] },
      NO_PUB_DETAILS,
      NO_AUTHOR_DETAILS,
      repoDetails,
    );

    const repoLink = panel.querySelector<HTMLAnchorElement>(
      "a[href='https://github.com/example-org/graph-toolkit']",
    );
    expect(repoLink?.textContent).toBe("example-org/graph-toolkit");

    store.set({ selection: { kind: "dept", id: 99 } });
    expect(panel.querySelector("a[href='https://github.com/example-org']")?.textContent).toBe(
      "example-org",
    );

    store.set({ selection: { kind: "dept", id: 98 } });
    expect(panel.querySelector("a[href^='https://github.com']")).toBeNull();
  });

  it('publication and repository cards: "Общее"/"Служебное" sections, authors as a list, OpenAlex right after DOI', async () => {
    const data = await loadSampleGraphData();
    const pubDetails = indexDetailsByKey(await loadSamplePubDetails());
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "P1" },
    });
    mountPanel(store, data, pubDetails, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    const sectionTitles = () =>
      [...panel.querySelectorAll(".panel-section__title")].map((el) => el.textContent);
    const labels = () => [...panel.querySelectorAll("dt")].map((el) => el.textContent);
    expect(sectionTitles()).toEqual(["Общее", "Служебное"]);
    expect(labels().indexOf("OpenAlex")).toBe(labels().indexOf("DOI") + 1);
    const authorsDd = [...panel.querySelectorAll("dt")].find(
      (el) => el.textContent === "Авторы",
    )?.nextElementSibling;
    expect(authorsDd?.querySelector(".panel-list")).not.toBeNull();

    store.set({ selection: { kind: "node", key: "R1" } });
    expect(sectionTitles()).toEqual(["Общее", "Служебное"]);
  });

  it("publication grants are a numbered list: the first three, the rest behind a button", async () => {
    const data = await loadSampleGraphData();
    const funding = ["11-11-11111", "22-22-22222", "33-33-33333", "44-44-44444"].map((key) => ({
      funder: "Russian Science Foundation",
      grant_id: key,
      grant_key: key,
    }));
    const pubDetails = indexDetailsByKey(
      (await loadSamplePubDetails()).map((d) => (d.key === "P1" ? { ...d, funding } : d)),
    );
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "P1" },
    });
    mountPanel(store, data, pubDetails, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    const list = () =>
      [...panel.querySelectorAll("dt")]
        .find((el) => el.textContent === "Гранты")
        ?.nextElementSibling?.querySelector(".panel-list");
    const grants = () => list()?.querySelectorAll("li:not(.panel-list__toggle)").length;
    expect(grants()).toBe(3);

    list()?.querySelector<HTMLButtonElement>(".panel-list__more")?.click();
    expect(grants()).toBe(4);
    expect(list()?.querySelector(".panel-list__more")?.textContent).toBe("Свернуть");
  });

  it("grant: the number in the publication card leads to the grant card with the article list and CSV", async () => {
    const data = await loadSampleGraphData();
    const details = await loadSamplePubDetails();
    const grant = {
      funder: "Russian Science Foundation",
      grant_id: "Grant 18-19-00627",
      grant_key: "18-19-00627",
    };
    const pubDetails = indexDetailsByKey(
      details.map((d) =>
        d.key === "P1" || d.key === "P3"
          ? {
              ...d,
              funding: [
                grant,
                { funder: "RFBR", grant_id: "18-19-", grant_key: null },
                { funder: "Priority 2030", grant_id: null, grant_key: null },
              ],
            }
          : d,
      ),
    );
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "P1" },
    });
    mountPanel(store, data, pubDetails, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    const grantsDd = [...panel.querySelectorAll("dt")].find(
      (el) => el.textContent === "Гранты",
    )?.nextElementSibling;
    expect(grantsDd?.textContent).toContain("Russian Science Foundation");
    expect(grantsDd?.textContent).toContain("18-19-");
    expect(grantsDd?.querySelectorAll(".panel-entity-ref")).toHaveLength(1);
    expect(grantsDd?.querySelector(".panel-entity-ref")?.textContent).toBe("18-19-00627");
    expect(grantsDd?.textContent).toContain("Priority 2030");
    expect(grantsDd?.querySelector(".panel-list")?.children).toHaveLength(3);

    grantsDd?.querySelector<HTMLButtonElement>(".panel-entity-ref")?.click();
    expect(store.get().selection).toEqual({ kind: "grant", key: "18-19-00627" });
    expect(store.get().tab).toBe(3);

    expect(panel.querySelector("h3")?.textContent).toBe(
      "Russian Science Foundation Grant 18-19-00627",
    );
    expect(panel.textContent).toContain("Russian Science Foundation");
    const csvLink = panel.querySelector<HTMLAnchorElement>("a[download]");
    expect(csvLink?.download).toBe("grant_18-19-00627.csv");
    const csv = decodeURIComponent(csvLink?.href.split(",").slice(1).join(",") ?? "");
    const lines = csv.replace("\uFEFF", "").split("\r\n");
    expect(lines[0]).toBe("OpenAlex ID,Title,Year,DOI,Journal,Type,Authors,Funder,Grant");
    expect(
      lines
        .slice(1)
        .map((line) => line.split(",")[0])
        .sort(),
    ).toEqual(["P1", "P3"]);
  });

  it("a grant from the URL before pubs-detail.json arrives shows a loading indicator, not an empty panel", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "grant", key: "18-19-00627" },
    });
    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);
    expect(panel.hidden).toBe(false);
    expect(panel.querySelector(".loading-indicator")).not.toBeNull();
  });

  it("the repository card shows the description (RepoDetail.description)", async () => {
    const data = await loadSampleGraphData();
    const repoDetails = indexDetailsByKey(await loadSampleRepoDetails());
    const repoDetail = repoDetails.get("R1");
    if (!repoDetail) throw new Error("repos-detail.sample.json must contain repository R1");
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "R1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, repoDetails);

    expect(panel.textContent).toContain(repoDetail.description);
  });

  it("the repository card shows the owner type, license and README presence", async () => {
    const data = await loadSampleGraphData();
    const repoDetails = indexDetailsByKey(await loadSampleRepoDetails());
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "R1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, repoDetails);

    expect(panel.textContent).toContain("organization");
    expect(panel.textContent).toContain("MIT");
    expect(panel.textContent).toContain("✓");
  });

  it("does not show the license row for a repository without one (R2 in the fixture)", async () => {
    const data = await loadSampleGraphData();
    const repoDetails = indexDetailsByKey(await loadSampleRepoDetails());
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "R2" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, repoDetails);

    expect(panel.textContent).not.toContain("Лицензия");
  });

  it("does not show the contributors/publications rows for a repository with no links", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "R4" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.textContent).not.toContain("Публикации");
  });

  it("the publication card shows the list of its authors (all_edges)", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "P1" },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.textContent).toContain("Иванов И.И.");
    expect(panel.textContent).toContain("Петрова А.С.");
  });

  it("shows the real publication title from pubDetails, not its key", async () => {
    const data = await loadSampleGraphData();
    const pubDetails = indexDetailsByKey(await loadSamplePubDetails());
    const pub = data.pubs[0];
    if (!pub) throw new Error("the fixture must contain at least one publication");
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: pub.key },
    });

    mountPanel(store, data, pubDetails, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    const title = panel.querySelector("h3")?.textContent;
    expect(title).toBe(pubDetails.get(pub.key)?.label);
    expect(title).not.toBe(pub.key);
  });

  it("the publication card shows the type, topics, abstract and an OpenAlex link", async () => {
    const data = await loadSampleGraphData();
    const pubDetails = indexDetailsByKey(await loadSamplePubDetails());
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "P1" },
    });

    mountPanel(store, data, pubDetails, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.textContent).toContain("article");
    expect(panel.textContent).toContain("Computer Science");
    expect(panel.textContent).toContain("Краткое описание метода раскладки графов.");

    const openalexLink = panel.querySelector(
      "a[href='https://openalex.org/W1000000001']",
    ) as HTMLAnchorElement | null;
    expect(openalexLink?.textContent).toBe("OpenAlex");
  });

  it("shows DOI and the code link as clickable <a> when pubDetails exists and there is no linked repository", async () => {
    const data = await loadSampleGraphData();
    const pubDetails = indexDetailsByKey(await loadSamplePubDetails());
    const detail = pubDetails.get("P4");
    if (!detail?.has_code || detail.code_url.length === 0) {
      throw new Error(
        "fixture pubs-detail.sample.json must contain P4 with has_code and at least one code_url",
      );
    }
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "P4" },
    });

    mountPanel(store, data, pubDetails, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    const doiLink = panel.querySelector("a[href^='https://doi.org/']") as HTMLAnchorElement | null;
    expect(doiLink?.textContent).toBe(detail.doi);
    expect(doiLink?.target).toBe("_blank");
    expect(doiLink?.rel).toContain("noopener");

    const codeLink = panel.querySelector(
      `a[href="${detail.code_url[0]}"]`,
    ) as HTMLAnchorElement | null;
    expect(codeLink?.textContent).toBe(detail.code_url[0]?.replace("https://github.com/", ""));
  });

  it("shows the link to the linked repository INSTEAD of code_url when the publication is linked to a repository (repo_pub_edges)", async () => {
    const data = await loadSampleGraphData();
    const pubDetails = indexDetailsByKey(await loadSamplePubDetails());
    const detail = pubDetails.get("P1");
    if (!detail?.has_code || detail.code_url.length === 0) {
      throw new Error("fixture pubs-detail.sample.json must contain P1 with has_code and code_url");
    }
    const repo = data.repos.find((r) => r.key === "R1");
    if (!repo) throw new Error("the fixture must contain repository R1");
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "P1" },
    });

    mountPanel(store, data, pubDetails, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.textContent).toContain(repo.label);
    expect(panel.querySelector(`a[href="${detail.code_url[0]}"]`)).toBeNull();
  });

  it("replaces a code_url with an unsafe scheme (javascript:) by about:blank instead of putting it in href", async () => {
    const data = await loadSampleGraphData();
    const pub = data.pubs.find((p) => p.key === "P2");
    if (!pub) throw new Error("the fixture must contain publication P2");
    const malicious: PubDetail = {
      key: pub.key,
      label: "Тестовая публикация",
      journal: "",
      doi: "",
      has_code: true,
      code_url: ["javascript:alert(1)"],
      type: "",
      fields: [],
      funding: [],
      versions: [],
      openalex_url: "",
      abstract: "",
    };
    const pubDetails = new Map([[pub.key, malicious]]);
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: pub.key },
    });

    mountPanel(store, data, pubDetails, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    const codeLink = panel.querySelector(`dd a`) as HTMLAnchorElement | null;
    expect(codeLink?.getAttribute("href")).toBe("about:blank");
  });

  it("does not show the code row when has_code === false, but still shows DOI", async () => {
    const data = await loadSampleGraphData();
    const pubDetails = indexDetailsByKey(await loadSamplePubDetails());
    const detail = pubDetails.get("P2");
    if (!detail || detail.has_code)
      throw new Error("the fixture must contain P2 with has_code: false");
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "P2" },
    });

    mountPanel(store, data, pubDetails, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.querySelector("a[href^='https://doi.org/']")).not.toBeNull();
    expect(panel.textContent).not.toContain("Код");
  });

  it("shows an edge card with both endpoints and the weight", async () => {
    const data = await loadSampleGraphData();
    const edge = data.coauth_edges[0];
    if (!edge) throw new Error("the fixture must contain at least one coauth edge");
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "edge", s: edge.s, t: edge.t, w: edge.w },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.hidden).toBe(false);
    expect(panel.textContent).toContain(String(edge.w));
  });

  it("clicking 'От'/'К' in the edge card goes to that node", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "edge", s: "A1", t: "A2", w: 2 },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    const toButton = [...panel.querySelectorAll("button.panel-entity-ref")].find(
      (button) => button.textContent === "Петрова А.С.",
    ) as HTMLButtonElement | undefined;
    if (!toButton)
      throw new Error("the link button for 'К' (A2, Петрова А.С.) must be in the edge card");

    toButton.click();

    expect(store.get().selection).toEqual({ kind: "node", key: "A2" });
  });

  it("the author-author edge card shows the list of shared publications", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "edge", s: "A1", t: "A2", w: 2 },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.textContent).toContain("Общие публикации");
    const dt = [...panel.querySelectorAll("dt")].find(
      (el) => el.textContent === "Общие публикации",
    );
    expect(dt?.classList.contains("panel-row--block")).toBe(true);
    const items = [...(dt?.nextElementSibling?.querySelectorAll("button.panel-entity-ref") ?? [])];
    expect(items.map((el) => el.textContent).sort()).toEqual(["P1", "P5"]);
  });

  it("the publication-publication edge card shows the list of shared authors", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "edge", s: "P1", t: "P2", w: 1 },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.textContent).toContain("Общие авторы");
    expect(panel.textContent).toContain("Иванов И.И.");
  });

  it("does not show the shared publications row when there really are none", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "edge", s: "A3", t: "A4", w: 1 },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.textContent).not.toContain("Общие публикации");
  });

  it("shows IS_VERSION in its true direction, without fake weight, in both languages", async () => {
    const data = {
      ...(await loadSampleGraphData()), pub_edges: [], version_edges: [{ s: "P2", t: "P1" }],
    };
    const store = new Store<AppState>({
      ...initialState(), tab: 3, selection: { kind: "edge", s: "P1", t: "P2", w: 0 },
    });
    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);
    const row = (label: string) => [...panel.querySelectorAll("dt")].find((dt) => dt.textContent === label)?.nextElementSibling;
    expect(row("От")?.textContent).toBe("P2");
    expect(row("К")?.textContent).toBe("P1");
    expect(row("Версия публикации (IS_VERSION)")?.textContent).toContain("→");
    expect(row("Вес")).toBeUndefined();
    store.set({ lang: "en" });
    expect(row("From")?.textContent).toBe("P2");
    expect(row("To")?.textContent).toBe("P1");
    expect(row("Publication version (IS_VERSION)")).toBeDefined();
    expect(row("Weight")).toBeUndefined();
    const source = row("From")?.querySelector("button") as HTMLButtonElement | null;
    if (!source) throw new Error("version endpoints must be clickable");
    source.click();
    expect(store.get().selection).toEqual({ kind: "node", key: "P2" });
    expect(store.get().tab).toBe(3);
  });

  it("shows version direction alongside shared-author weight and shared authors", async () => {
    const data = {
      ...(await loadSampleGraphData()),
      pub_edges: [{ s: "P1", t: "P2", w: 3 }], version_edges: [{ s: "P2", t: "P1" }],
    };
    const store = new Store<AppState>({
      ...initialState(), tab: 3, selection: { kind: "edge", s: "P1", t: "P2", w: 3 },
    });
    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);
    const weight = [...panel.querySelectorAll("dt")].find((dt) => dt.textContent === "Вес");
    expect(weight?.nextElementSibling?.textContent).toBe("3");
    expect(panel.textContent).toContain("Версия публикации (IS_VERSION)");
    expect(panel.textContent).toContain("Общие авторы");
    expect(panel.textContent).toContain("Иванов И.И.");
  });

  it("preserves both directed version records in a single visual pair's card", async () => {
    const data = {
      ...(await loadSampleGraphData()), pub_edges: [],
      version_edges: [{ s: "P1", t: "P2" }, { s: "P2", t: "P1" }],
    };
    const store = new Store<AppState>({
      ...initialState(), tab: 3, selection: { kind: "edge", s: "P1", t: "P2", w: 0 },
    });
    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);
    const rows = [...panel.querySelectorAll("dt")].filter((dt) => dt.textContent === "Версия публикации (IS_VERSION)");
    expect(rows.map((dt) => [...(dt.nextElementSibling?.querySelectorAll("button") ?? [])].map((ref) => ref.textContent)))
      .toEqual([["P1", "P2"], ["P2", "P1"]]);
  });

  it("shows a department card with summary numbers", async () => {
    const data = await loadSampleGraphData();
    const dept = data.departments[0];
    if (!dept) throw new Error("the fixture must contain at least one department");
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "dept", id: dept.id },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    expect(panel.hidden).toBe(false);
    expect(panel.querySelector("h3")?.textContent).toBe(dept.name);
    expect(panel.textContent).toContain(String(dept.n_authors));
    expect(panel.textContent).toContain(String(dept.n_repos));
    expect(panel.querySelector(".panel-kind")?.textContent).toBe("Департамент");
    expect(panel.querySelector(".panel-back")?.textContent).toBe("← Обзор");
  });

  it("the department card shows related departments by descending weight (dept_edges)", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>({ ...initialState(), selection: { kind: "dept", id: 0 } });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    const dept1 = data.departments.find((d) => d.id === 1);
    const dept2 = data.departments.find((d) => d.id === 2);
    if (!dept1 || !dept2) throw new Error("the fixture must contain departments 1 and 2");

    const text = panel.textContent ?? "";
    expect(text).toContain("Связанные департаменты");
    const dt = [...panel.querySelectorAll("dt")].find(
      (el) => el.textContent === "Связанные департаменты",
    );
    expect(dt?.classList.contains("panel-row--block")).toBe(true);
    expect(text.indexOf(dept1.name)).toBeGreaterThan(-1);
    expect(text.indexOf(dept1.name)).toBeLessThan(text.indexOf(dept2.name));
  });

  it("clicking a related department makes it the new selection", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>({ ...initialState(), selection: { kind: "dept", id: 0 } });
    const dept1 = data.departments.find((d) => d.id === 1);
    if (!dept1) throw new Error("the fixture must contain department 1");

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);

    const dept1Button = [...panel.querySelectorAll("button.panel-entity-ref")].find(
      (button) => button.textContent === dept1.name,
    ) as HTMLButtonElement | undefined;
    if (!dept1Button) throw new Error("the link button for department 1 must be in the card");

    dept1Button.click();

    expect(store.get().selection).toEqual({ kind: "dept", id: 1 });
  });

  it('returns to the "Обзор" card when selection is reset to null', async () => {
    const data = await loadSampleGraphData();
    const author = data.authors[0];
    if (!author) throw new Error("the fixture must contain at least one author");
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: author.key },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, NO_REPO_DETAILS);
    expect(panel.querySelector("h3")?.textContent).toBe(author.label);

    store.set({ selection: null });
    expect(panel.hidden).toBe(false);
    expect(panel.querySelector("h3")?.textContent).toBe("Обзор");
  });

  it("shows a loading indicator while authorDetails is still empty (the file has not been merged yet)", async () => {
    const data = await loadSampleGraphData();
    const author = data.authors[0];
    if (!author) throw new Error("the fixture must contain at least one author");
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: author.key },
    });

    mountPanel(store, data, NO_PUB_DETAILS, new Map(), NO_REPO_DETAILS);

    expect(panel.querySelector(".loading-indicator")).not.toBeNull();
    expect(panel.textContent).toContain("Подробнее");
  });

  it("after authorDetails is merged and store.notify() arrives, the indicator is replaced by the real fields", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: "A1" },
    });
    const authorDetails = new Map<string, AuthorDetail>();

    mountPanel(store, data, NO_PUB_DETAILS, authorDetails, NO_REPO_DETAILS);
    expect(panel.querySelector(".loading-indicator")).not.toBeNull();

    mergeDetailsInto(authorDetails, await loadSampleAuthorDetails());
    store.notify();

    expect(panel.querySelector(".loading-indicator")).toBeNull();
    expect(panel.textContent).toContain("к.т.н.");
  });

  it("shows a loading indicator for a repository while repoDetails is still empty", async () => {
    const data = await loadSampleGraphData();
    const repo = data.repos[0];
    if (!repo) throw new Error("the fixture must contain at least one repository");
    const store = new Store<AppState>({
      ...initialState(),
      selection: { kind: "node", key: repo.key },
    });

    mountPanel(store, data, NO_PUB_DETAILS, NO_AUTHOR_DETAILS, new Map());

    expect(panel.querySelector(".loading-indicator")).not.toBeNull();
  });
});
