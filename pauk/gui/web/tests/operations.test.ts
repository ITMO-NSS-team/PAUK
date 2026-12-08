import { afterEach, describe, expect, it, vi } from "vitest";
import { initialState } from "../src/features/operations/data";
import { mountOperations } from "../src/features/operations";
import { renderBackups, renderSite, renderStatus } from "../src/features/operations/view";

afterEach(() => {
  window.dispatchEvent(new Event("pagehide"));
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
  history.replaceState(null, "", location.pathname);
});

describe("operations", () => {
  it("starts without synthetic services, backups or releases", () => {
    const state = initialState();
    expect(state.services).toEqual([]);
    expect(state.backups).toEqual([]);
    expect(state.live).toBeNull();
    expect(renderStatus(state)).not.toContain("Все работают");
    expect(renderSite(state)).not.toContain("OSA");
  });

  it("escapes observed service names and failed health details", () => {
    const state = initialState();
    state.services = [
      {
        name: "<script>bad</script>",
        ports: "8520-8529",
        role: "test",
        version: "test",
        cpu: "—",
        memory: "—",
        icon: "database",
        status: "<error>",
        healthy: false,
      },
    ];
    state.checks = [{ label: "Probe", healthy: false, detail: "<failed>" }];
    const html = renderStatus(state);
    expect(html).toContain("&lt;script&gt;bad&lt;/script&gt;");
    expect(html).toContain("&lt;failed&gt;");
    expect(html).toContain("8520-8529");
    expect(html).not.toContain("Все работают");
  });

  it("lists legacy archives without offering managed restore or deletion", () => {
    const state = initialState();
    state.backups = [
      {
        id: "old",
        name: "old",
        created: "2026-01-01T00:00:00Z",
        size: "1 ГБ",
        managed: false,
        components: ["Neo4j"],
        verified: false,
        restored: false,
      },
    ];
    const html = renderBackups(state);
    expect(html).toContain("Старый формат");
    expect(html).toContain("Neo4j");
    expect(html).toContain("Ручное восстановление");
    expect(html).not.toContain('data-action="restore-backup"');
    expect(html).not.toContain('data-action="delete-backup"');
  });

  it("loads desktop statuses without credentials or an account menu", async () => {
    const fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => initialState(),
    });
    vi.stubGlobal("fetch", fetch);
    vi.stubGlobal("matchMedia", () => ({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }));
    document.body.innerHTML =
      '<div id="ops-app"></div><dialog id="ops-dialog"></dialog><div id="ops-toast"></div>';
    Object.defineProperty(HTMLDialogElement.prototype, "close", {
      value: vi.fn(),
      configurable: true,
    });
    mountOperations();
    await vi.waitFor(() => expect(fetch).toHaveBeenCalled());
    expect(fetch).toHaveBeenCalledWith(
      "/api/ops/state",
      expect.objectContaining({ credentials: "omit" }),
    );
    expect(document.querySelector('[data-action="account"]')).toBeNull();
  });

  it("keeps occupied ports visible and sends the selected port when stopping a release", async () => {
    const state = initialState();
    const release = {
      id: "published",
      commit: "a1",
      branch: "main",
      created: "today",
      snapshot: "today",
    };
    state.live = release;
    state.archive = [{ ...release, id: "saved" }];
    state.archiveSlots = [
      { port: 8522, releaseId: release.id },
      { port: 8523, releaseId: release.id },
      { port: 8524, releaseId: "missing-metadata" },
    ];
    state.host = "localhost";
    const fetch = vi.fn(async (_url: string, options: RequestInit) => ({
      ok: true,
      json: async () =>
        options.method === "POST"
          ? { id: "operation", title: "Остановка архива", stages: [], logs: [] }
          : state,
    }));
    vi.stubGlobal("fetch", fetch);
    vi.stubGlobal("matchMedia", () => ({ matches: false, addEventListener: vi.fn() }));
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    history.replaceState(null, "", "#site");
    document.body.innerHTML =
      '<div id="ops-app"></div><dialog id="ops-dialog"></dialog><div id="ops-toast"></div>';
    const dialog = document.querySelector("dialog");
    if (!dialog) throw new Error("Missing operations dialog");
    Object.defineProperties(dialog, {
      close: {
        value: () => {
          dialog.open = false;
        },
      },
      showModal: {
        value: () => {
          dialog.open = true;
        },
      },
    });

    mountOperations();

    await vi.waitFor(() => expect(document.body.textContent).toContain("3 из 8 заняты"));
    document
      .querySelector<HTMLButtonElement>('[data-action="open-archive"][data-id="8523"]')
      ?.click();
    expect(open).toHaveBeenCalledWith("http://localhost:8523/", "_blank", "noopener");

    document
      .querySelector<HTMLButtonElement>('[data-action="start-archive"][data-id="saved"]')
      ?.click();
    expect(Array.from(dialog.querySelectorAll("option"), (option) => option.value)).toEqual([
      "8525",
      "8526",
      "8527",
      "8528",
      "8529",
    ]);

    document
      .querySelector<HTMLButtonElement>('[data-action="stop-archive"][data-id="8523"]')
      ?.click();
    expect(dialog.textContent).toContain("published · порт 8523");
    dialog
      .querySelector("form")
      ?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    await vi.waitFor(() =>
      expect(fetch).toHaveBeenCalledWith(
        "/api/ops/commands",
        expect.objectContaining({
          body: JSON.stringify({
            action: "stop-archive",
            id: "published",
            confirmation: "",
            port: 8523,
          }),
        }),
      ),
    );
  });

  it("does not contact the control plane on unsupported mobile devices", () => {
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    vi.stubGlobal("matchMedia", () => ({
      matches: true,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }));
    document.body.innerHTML =
      '<div id="ops-app"></div><dialog id="ops-dialog"></dialog><div id="ops-toast"></div>';
    Object.defineProperty(HTMLDialogElement.prototype, "close", {
      value: vi.fn(),
      configurable: true,
    });
    mountOperations();
    expect(fetch).not.toHaveBeenCalled();
    expect(document.getElementById("ops-app")?.hasAttribute("inert")).toBe(true);
  });
});
