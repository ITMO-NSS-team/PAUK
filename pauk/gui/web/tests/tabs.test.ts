import { describe, expect, it, vi } from "vitest";
import type { AuthorDetail, GraphData, PubDetail, RepoDetail } from "../src/contracts/graph";
import { indexDetailsByKey, loadGraphData } from "../src/core/data";
import { Store, type AppState } from "../src/core/state";
import { buildSearchIndex, searchHits } from "../src/features/search/index";
import { mountTabs } from "../src/features/tabs";
import { authorsTab } from "../src/features/tabs/authors";
import { pubsTab } from "../src/features/tabs/pubs";
import { reposTab } from "../src/features/tabs/repos";
import { loadSampleGraphData, loadSamplePubDetails } from "./fixtures";

const NO_PUB_DETAILS = new Map<string, PubDetail>();
const NO_REPO_DETAILS = new Map<string, RepoDetail>();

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

function listItems(container: HTMLElement): HTMLButtonElement[] {
  return Array.from(container.querySelectorAll<HTMLButtonElement>(".tab-list-item"));
}

function manyAuthorsData(count: number): GraphData {
  return {
    departments: [],
    dept_edges: [],
    authors: Array.from({ length: count }, (_, i) => ({
      key: `A${i}`,
      kind: "author" as const,
      dept: 0,
      label: `Автор ${String(i).padStart(2, "0")}`,
      label_en: `Author ${String(i).padStart(2, "0")}`,
      pubs_count: count - i,
      rank: 1,
      gx: i,
      gy: i,
    })),
    coauth_edges: [],
    repos: [],
    repo_edges: [],
    repo_author_edges: [],
    repo_pub_edges: [],
    pubs: [],
    pub_edges: [],
    all_edges: [],
  };
}

describe("authorsTab", () => {
  it("keeps an unlabeled author visible and selectable by ID after a language change", () => {
    const data = manyAuthorsData(1);
    const author = data.authors[0];
    if (!author) throw new Error("the fixture must contain an author");
    author.label = "";
    author.label_en = " \t";
    const store = new Store<AppState>(initialState());
    const container = document.createElement("div");
    const cleanup = authorsTab.mount(container, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);
    expect(listItems(container)[0]?.textContent).toContain("A0");
    store.set({ lang: "en" });
    expect(listItems(container)[0]?.textContent).toContain("A0");
    listItems(container)[0]?.click();
    expect(store.get().selection).toEqual({ kind: "node", key: "A0" });
    cleanup();
  });

  it("renders authors by descending pubs_count and highlights the selected one", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState());
    const container = document.createElement("div");

    authorsTab.mount(container, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);

    const sorted = [...data.authors].sort((a, b) => b.pubs_count - a.pubs_count);
    expect(listItems(container).map((el) => el.textContent)).toEqual(
      sorted.slice(0, 5).map((a) => `${a.label}${a.pubs_count}`),
    );

    const first = sorted[0];
    if (!first) throw new Error("the fixture must contain at least one author");
    store.set({ selection: { kind: "node", key: first.key } });

    expect(listItems(container)[0]?.classList.contains("tab-list-item--selected")).toBe(true);
  });

  it("external authors appear in the list only with the filter on", async () => {
    const sample = await loadSampleGraphData();
    const [first, ...rest] = [...sample.authors].sort((a, b) => b.pubs_count - a.pubs_count);
    if (!first) throw new Error("the fixture must contain at least one author");
    const data = { ...sample, authors: [{ ...first, is_itmo: false }, ...rest] };
    const store = new Store<AppState>(initialState());
    const container = document.createElement("div");

    authorsTab.mount(container, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);
    expect(listItems(container).map((el) => el.textContent)).not.toContain(
      `${first.label}${first.pubs_count}`,
    );

    store.set({ filters: { ...store.get().filters, showExternalAuthors: true } });
    expect(listItems(container)[0]?.textContent).toBe(`${first.label}${first.pubs_count}`);
  });

  it("switching lang to en shows label_en instead of label", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState());
    const container = document.createElement("div");

    authorsTab.mount(container, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);
    store.set({ lang: "en" });

    const sorted = [...data.authors].sort((a, b) => b.pubs_count - a.pubs_count);
    expect(listItems(container).map((el) => el.textContent)).toEqual(
      sorted.slice(0, 5).map((a) => `${a.label_en}${a.pubs_count}`),
    );
  });

  it("clicking an author writes the selection to the store, the camera flight is done by map/build.ts, not the tab", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState());
    const container = document.createElement("div");

    authorsTab.mount(container, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);
    listItems(container)[0]?.click();

    const author = [...data.authors].sort((a, b) => b.pubs_count - a.pubs_count)[0];
    expect(store.get().selection).toEqual({ kind: "node", key: author?.key });
  });

  it("finds full names after details load while showing only initials", async () => {
    const data = await loadSampleGraphData();
    const author = data.authors.find((a) => a.label === "Иванов И.И.");
    if (!author) throw new Error("expected Иванов in the fixture");
    const store = new Store<AppState>(initialState());
    const container = document.createElement("div");
    const details = new Map<string, AuthorDetail>();
    authorsTab.mount(container, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS, details);
    const input = container.querySelector<HTMLInputElement>(".tab-search");
    if (!input) throw new Error("missing search input");
    input.value = "Ivanov Ivan";
    input.dispatchEvent(new Event("input"));
    expect(listItems(container)).toHaveLength(0);
    details.set(author.key, { key: author.key, name_en: "Ivanov Ivan" });
    store.notify();
    expect(listItems(container).map((el) => el.textContent)).toEqual(["Иванов И.И.4"]);
  });

  it("the search field filters the list by substring of the label, case-insensitively", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState());
    const container = document.createElement("div");

    authorsTab.mount(container, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);
    const search = container.querySelector<HTMLInputElement>(".tab-search");
    if (!search) throw new Error("the tab must contain a search field");

    search.value = "иванов";
    search.dispatchEvent(new Event("input"));

    expect(listItems(container).map((el) => el.textContent)).toEqual(["Иванов И.И.4"]);
  });

  it("an empty search query shows the whole list again", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState());
    const container = document.createElement("div");

    authorsTab.mount(container, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);
    const search = container.querySelector<HTMLInputElement>(".tab-search");
    if (!search) throw new Error("the tab must contain a search field");

    search.value = "иванов";
    search.dispatchEvent(new Event("input"));
    search.value = "";
    search.dispatchEvent(new Event("input"));

    expect(listItems(container)).toHaveLength(5);
  });

  it("a query with no matches shows 'Ничего не найдено' instead of an empty list", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState());
    const container = document.createElement("div");

    authorsTab.mount(container, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);
    const search = container.querySelector<HTMLInputElement>(".tab-search");
    if (!search) throw new Error("the tab must contain a search field");

    search.value = "лщывалщыв";
    search.dispatchEvent(new Event("input"));

    expect(listItems(container)).toHaveLength(0);
    expect(container.querySelector(".tab-empty")?.textContent).toBe("Ничего не найдено");
  });
});

describe("reposTab", () => {
  it("uses the same label in search and the list when loading a legacy cache", async () => {
    const sample = await loadSampleGraphData();
    const labels = [true, null, 7, "   ", undefined, "Valid name"];
    const repos = labels.map((label, index) => ({
      ...sample.repos[0],
      key: `legacy-${index}`,
      label,
    }));
    const response = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValue(Response.json({ ...sample, repos }));
    try {
      const data = await loadGraphData("/graph-data.json");
      const index = buildSearchIndex(data, "ru", NO_PUB_DETAILS, NO_REPO_DETAILS);
      const expected = [...repos.slice(0, -1).map((repo) => repo.key), "Valid name"];
      expect(searchHits(index, "legacy-").map((hit) => hit.label)).toEqual(expected.slice(0, -1));
      expect(searchHits(index, "valid name").map((hit) => hit.key)).toEqual(["legacy-5"]);

      const container = document.createElement("div");
      reposTab.mount(
        container,
        new Store<AppState>(initialState()),
        data,
        NO_PUB_DETAILS,
        NO_REPO_DETAILS,
      );
      const displayed = listItems(container).map((el) => el.textContent);
      const next = container.querySelectorAll<HTMLButtonElement>(".tab-pagination__button")[1];
      expect(next?.disabled).toBe(false);
      next?.click();
      expect([...displayed, ...listItems(container).map((el) => el.textContent)]).toEqual(
        expected.map((label) => `${label}★ ${sample.repos[0]?.stars}`),
      );
    } finally {
      response.mockRestore();
    }
  });

  it("sorts repositories by stars in descending order", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState());
    const container = document.createElement("div");

    reposTab.mount(container, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);

    const stars = listItems(container).map((el) => Number(el.textContent?.match(/\d+/)?.[0]));
    expect(stars).toEqual([...stars].sort((a, b) => b - a));
  });
});

describe("mountTabs tab switching", () => {
  function buttonsMarkup(): HTMLElement {
    const nav = document.createElement("nav");
    nav.innerHTML = `
      <button type="button" data-tab="1">Авторы</button>
      <button type="button" data-tab="2">Репозитории</button>
      <button type="button" data-tab="3">Публикации</button>
    `;
    return nav;
  }

  it("by default mounts tab 1 (authors) and highlights its button", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState());
    const buttons = buttonsMarkup();
    const content = document.createElement("div");

    mountTabs(buttons, content, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);

    expect(listItems(content)).toHaveLength(5);
    expect(buttons.querySelector('[data-tab="1"]')?.classList.contains("tab-button--active")).toBe(
      true,
    );
  });

  it("clicking a tab button unmounts the old tab and mounts the new one", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState());
    const buttons = buttonsMarkup();
    const content = document.createElement("div");

    mountTabs(buttons, content, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);
    (buttons.querySelector('[data-tab="2"]') as HTMLButtonElement).click();

    expect(store.get().tab).toBe(2);
    expect(listItems(content)).toHaveLength(data.repos.length);
    expect(buttons.querySelector('[data-tab="2"]')?.classList.contains("tab-button--active")).toBe(
      true,
    );
    expect(buttons.querySelector('[data-tab="1"]')?.classList.contains("tab-button--active")).toBe(
      false,
    );
  });

  it("clicking a tab button does not touch selection by itself, resetting a stale selection on graph rebuild is done by map/build.ts::mountReactiveGraph (see tests/build.test.ts)", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState({ selection: { kind: "node", key: "A1" } }));
    const buttons = buttonsMarkup();
    const content = document.createElement("div");

    mountTabs(buttons, content, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);
    (buttons.querySelector('[data-tab="2"]') as HTMLButtonElement).click();

    expect(store.get().selection).toEqual({ kind: "node", key: "A1" });
  });
});

describe("pubsTab", () => {
  it("publications without a year (year === null) go to the end of the list", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState());
    const container = document.createElement("div");

    pubsTab.mount(container, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);

    const years = listItems(container).map((el) => el.textContent?.includes("неизвестен"));
    const firstUnknownIndex = years.indexOf(true);
    if (firstUnknownIndex !== -1) {
      expect(years.slice(firstUnknownIndex).every(Boolean)).toBe(true);
    }
  });

  it("shows the real publication title from pubDetails instead of the key", async () => {
    const data = await loadSampleGraphData();
    const pubDetails = indexDetailsByKey(await loadSamplePubDetails());
    const store = new Store<AppState>(initialState());
    const container = document.createElement("div");

    pubsTab.mount(container, store, data, pubDetails, NO_REPO_DETAILS);

    const readLabels = () =>
      Array.from(container.querySelectorAll(".tab-list-item__label"), (el) => el.textContent);
    const labels = readLabels();
    container
      .querySelector<HTMLButtonElement>('.tab-pagination__button[aria-label="Следующая страница"]')
      ?.click();
    labels.push(...readLabels());
    for (const pub of data.pubs) {
      expect(labels).toContain(pubDetails.get(pub.key)?.label);
    }
  });
});

describe("createNodeListTab paged list (TAB_LIST_CONFIG.pageSize)", () => {
  it('shows the section label ("Быстрый поиск"/"Quick Search") for the current language', async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState({ lang: "ru" }));
    const container = document.createElement("div");

    authorsTab.mount(container, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);
    expect(container.querySelector(".sidebar-section-label")?.textContent).toBe("Быстрый поиск");

    store.set({ lang: "en" });
    expect(container.querySelector(".sidebar-section-label")?.textContent).toBe("Quick Search");
  });

  it("cuts the list to TAB_LIST_CONFIG.pageSize rows at a time and pages with '‹'/'›'", () => {
    const data = manyAuthorsData(25);
    const store = new Store<AppState>(initialState());
    const container = document.createElement("div");

    authorsTab.mount(container, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);

    expect(listItems(container)).toHaveLength(5);
    expect(listItems(container)[0]?.textContent).toContain("Автор 00");
    expect(container.querySelector(".tab-pagination__status")?.textContent).toBe("1 / 5");

    const next = container.querySelector<HTMLButtonElement>(
      '.tab-pagination__button[aria-label="Следующая страница"]',
    );
    if (!next) throw new Error("there must be a 'next page' button");
    next.click();

    expect(listItems(container)).toHaveLength(5);
    expect(listItems(container)[0]?.textContent).toContain("Автор 05");
    expect(container.querySelector(".tab-pagination__status")?.textContent).toBe("2 / 5");

    const prev = container.querySelector<HTMLButtonElement>(
      '.tab-pagination__button[aria-label="Предыдущая страница"]',
    );
    if (!prev) throw new Error("there must be a 'previous page' button");
    prev.click();

    expect(listItems(container)[0]?.textContent).toContain("Автор 00");
    expect(container.querySelector(".tab-pagination__status")?.textContent).toBe("1 / 5");
  });

  it("a new search query resets the page to the first", () => {
    const data = manyAuthorsData(25);
    const store = new Store<AppState>(initialState());
    const container = document.createElement("div");

    authorsTab.mount(container, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);
    container
      .querySelector<HTMLButtonElement>('.tab-pagination__button[aria-label="Следующая страница"]')
      ?.click();
    expect(container.querySelector(".tab-pagination__status")?.textContent).toBe("2 / 5");

    const search = container.querySelector<HTMLInputElement>(".tab-search");
    if (!search) throw new Error("the tab must contain a search field");
    search.value = "Автор 1";
    search.dispatchEvent(new Event("input"));

    expect(listItems(container)).toHaveLength(5);
    expect(container.querySelector(".tab-pagination__status")?.textContent).toBe("1 / 2");
  });

  it("a short list (less than pageSize) shows no pagination at all", async () => {
    const data = manyAuthorsData(4);
    const store = new Store<AppState>(initialState());
    const container = document.createElement("div");

    authorsTab.mount(container, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);

    expect(container.querySelector(".tab-pagination")?.children).toHaveLength(0);
  });
});

describe("publication visibility", () => {
  it("uses the map's year limit in the sidebar", async () => {
    const data = await loadSampleGraphData();
    const store = new Store<AppState>(initialState({ tab: 3 }));
    const container = document.createElement("div");
    const unmount = pubsTab.mount(container, store, data, NO_PUB_DETAILS, NO_REPO_DETAILS);
    store.set({ filters: { ...store.get().filters, yearMax: 2000 } });
    const expected = data.pubs.filter((pub) => pub.year === null || pub.year <= 2000);
    expect(listItems(container)).toHaveLength(expected.length);
    unmount();
  });
});
