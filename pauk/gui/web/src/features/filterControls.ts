import { FILTER_CONFIG } from "../core/config";
import { t, type Lang } from "../core/i18n";

const DISPLAY_SLIDERS = {
  edgeZoomThreshold: { ...FILTER_CONFIG.edgeZoom, label: "filter.edgeZoom" },
  labelZoomThreshold: { ...FILTER_CONFIG.labelZoom, label: "filter.labelZoom" },
  nodeSize: { ...FILTER_CONFIG.nodeSize, label: "filter.nodeSize" },
  regionZoomThreshold: { ...FILTER_CONFIG.regionZoom, label: "filter.regionZoom" },
  regionMinNodes: { ...FILTER_CONFIG.regionMinNodes, label: "filter.regionMinNodes" },
} as const;

type DisplaySlider = keyof typeof DISPLAY_SLIDERS;
export type DisplaySettings = Record<DisplaySlider, number>;

export function buildDisplaySliders(
  values: DisplaySettings,
  lang: Lang,
  change: (key: DisplaySlider, value: number) => void,
  zoomMax?: number,
): HTMLElement[] {
  return (Object.keys(DISPLAY_SLIDERS) as DisplaySlider[]).map((key) => {
    const config = DISPLAY_SLIDERS[key];
    return buildFilterRow({
      ...config,
      max:
        zoomMax !== undefined && (key === "edgeZoomThreshold" || key === "labelZoomThreshold")
          ? zoomMax
          : config.max,
      key,
      label: t(config.label, lang),
      value: values[key],
      onChange: (value) => change(key, value),
    }).row;
  });
}

interface FilterElements {
  row: HTMLElement;
  input: HTMLInputElement;
  dispose(): void;
}

interface FilterRowOptions {
  key: string;
  label: string;
  min: number;
  max: number;
  step?: number;
  value: number;
  onChange: (value: number) => void;
}

export function buildFilterRow(options: FilterRowOptions): FilterElements {
  const row = document.createElement("label");
  row.className = "filter-row";

  const label = document.createElement("span");
  label.className = "filter-row__label";
  label.textContent = options.label;

  const input = document.createElement("input");
  input.type = "range";
  input.dataset.filter = options.key;
  input.min = String(options.min);
  input.max = String(Math.max(options.max, options.value));
  input.step = String(options.step ?? 1);
  input.value = String(options.value);

  const value = document.createElement("span");
  value.className = "filter-row__value";
  value.textContent = String(options.value);

  let timer: ReturnType<typeof setTimeout> | undefined;
  let dragging: AbortController | undefined;
  let appliedValue = options.value;
  let lastValue = options.value;

  function schedule(): void {
    clearTimeout(timer);
    if (dragging || appliedValue === lastValue) return;
    timer = setTimeout(() => {
      appliedValue = lastValue;
      options.onChange(appliedValue);
    }, FILTER_CONFIG.debounceMs);
  }

  function sync(): void {
    clearTimeout(timer);
    dragging?.abort();
    dragging = undefined;
    appliedValue = Number(input.value);
    lastValue = appliedValue;
    value.textContent = input.value;
    delete input.dataset.tilt;
  }

  function onPointerDown(event: PointerEvent): void {
    delete input.dataset.tilt;
    if (event.button !== 0 || !event.isPrimary) return;
    clearTimeout(timer);
    dragging?.abort();
    dragging = new AbortController();
    const { signal } = dragging;
    function finish(pointer: PointerEvent): void {
      if (pointer.pointerId !== event.pointerId) return;
      dragging?.abort();
      dragging = undefined;
      schedule();
    }
    window.addEventListener("pointerup", finish, { signal });
    window.addEventListener("pointercancel", finish, { signal });
  }

  function onInput(): void {
    value.textContent = input.value;
    const parsed = Number(input.value);
    if (parsed !== lastValue) input.dataset.tilt = parsed < lastValue ? "left" : "right";
    lastValue = parsed;
    schedule();
  }

  input.addEventListener("filter-sync", sync);
  input.addEventListener("pointerdown", onPointerDown);
  input.addEventListener("input", onInput);
  row.append(label, input, value);
  return {
    row,
    input,
    dispose() {
      clearTimeout(timer);
      dragging?.abort();
      input.removeEventListener("filter-sync", sync);
      input.removeEventListener("pointerdown", onPointerDown);
      input.removeEventListener("input", onInput);
    },
  };
}

interface CheckboxRowOptions {
  key: string;
  label: string;
  hint?: string;
  checked: boolean;
  onChange: (checked: boolean) => void;
}

export function buildCheckboxRow(options: CheckboxRowOptions): FilterElements {
  const row = document.createElement("label");
  row.className = "filter-row";

  const input = document.createElement("input");
  input.type = "checkbox";
  input.dataset.filter = options.key;
  input.checked = options.checked;
  const onChange = () => options.onChange(input.checked);
  input.addEventListener("change", onChange);

  const label = document.createElement("span");
  label.className = "filter-row__label";
  label.textContent = options.label;

  row.append(input, label);
  if (options.hint) {
    const description = document.createElement("span");
    description.id = `filter-hint-${options.key}`;
    description.className = "filter-row__hint";
    description.textContent = options.hint;
    label.id = `filter-label-${options.key}`;
    input.setAttribute("aria-labelledby", label.id);
    input.setAttribute("aria-describedby", description.id);

    row.classList.add("filter-row--has-hint");
    const control = document.createElement("span");
    control.className = "filter-row__control";
    input.replaceWith(control);
    control.append(input, description);
  }
  return { row, input, dispose: () => input.removeEventListener("change", onChange) };
}
