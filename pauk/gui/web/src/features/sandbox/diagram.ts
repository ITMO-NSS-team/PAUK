import type { NodeKind } from "../../contracts/graph";

export const LANES = ["author", "pub", "repo"] as const satisfies readonly NodeKind[];

export interface DiagramEdge {
  from: string;
  to: string;
  highlighted: boolean;
}

export function mountSandboxColumns(
  viewport: HTMLElement,
  canvas: HTMLCanvasElement,
  nodes: ReadonlyMap<string, HTMLButtonElement>,
  colors: () => { edge: string; accent: string },
) {
  let edges: readonly DiagramEdge[] = [];
  let frame = 0;

  function draw(): void {
    frame = 0;
    const { clientWidth: width, clientHeight: height } = viewport;
    if (!width || !height) return;
    const ratio = window.devicePixelRatio || 1;
    const pixelWidth = Math.round(width * ratio);
    const pixelHeight = Math.round(height * ratio);
    if (canvas.width !== pixelWidth) canvas.width = pixelWidth;
    if (canvas.height !== pixelHeight) canvas.height = pixelHeight;
    canvas.style.width = `${width}px`;
    canvas.style.height = `${height}px`;
    const context = canvas.getContext("2d");
    if (!context) return;
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    context.clearRect(0, 0, width, height);

    const origin = viewport.getBoundingClientRect();
    const points = new Map(
      Array.from(nodes, ([key, node]) => {
        const rect = node.getBoundingClientRect();
        return [
          key,
          {
            left: rect.left - origin.left,
            right: rect.right - origin.left,
            y: rect.top + rect.height / 2 - origin.top,
          },
        ] as const;
      }),
    );
    const { edge, accent } = colors();
    for (const highlight of [false, true]) {
      context.beginPath();
      context.strokeStyle = highlight ? accent : edge;
      context.globalAlpha = highlight ? 0.85 : 0.62;
      context.lineWidth = highlight ? 1.7 : 1;
      for (const connection of edges) {
        if (connection.highlighted !== highlight) continue;
        const a = points.get(connection.from);
        const b = points.get(connection.to);
        if (!a || !b || Math.max(a.y, b.y) < 0 || Math.min(a.y, b.y) > height) continue;

        if (a.left === b.left) {
          const bend = a.left - Math.min(20, 9 + Math.abs(a.y - b.y) / 30);
          context.moveTo(a.left, a.y);
          context.bezierCurveTo(bend, a.y, bend, b.y, b.left, b.y);
        } else {
          const [left, right] = a.left < b.left ? [a, b] : [b, a];
          const middle = (left.right + right.left) / 2;
          context.moveTo(left.right, left.y);
          context.bezierCurveTo(middle, left.y, middle, right.y, right.left, right.y);
        }
      }
      context.stroke();
    }
  }

  function schedule(): void {
    if (!frame) frame = requestAnimationFrame(draw);
  }

  viewport.addEventListener("scroll", schedule, { passive: true });
  new ResizeObserver(schedule).observe(viewport);

  return {
    update(connections: readonly DiagramEdge[]) {
      edges = connections;
      schedule();
    },
    clear() {
      cancelAnimationFrame(frame);
      frame = 0;
      edges = [];
      canvas.width = canvas.height = 1;
    },
  };
}
