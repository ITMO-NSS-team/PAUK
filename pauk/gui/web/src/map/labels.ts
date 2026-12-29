import type { Settings } from "sigma/settings";
import type { NodeDisplayData, PartialButFor } from "sigma/types";
import { MAP_CONFIG } from "../core/config";

export type LabelNode = PartialButFor<NodeDisplayData, "x" | "y" | "size" | "label" | "color"> & {
  key?: string;
  keepLabel?: boolean;
};

export function drawNodeLabels(
  context: CanvasRenderingContext2D,
  nodes: LabelNode[],
  settings: Pick<Settings, "labelFont" | "labelSize" | "labelWeight">,
  halo: string,
  showUnpinned: boolean,
): void {
  context.font = `${settings.labelWeight} ${settings.labelSize}px ${settings.labelFont}`;
  context.lineJoin = "round";
  context.lineWidth = MAP_CONFIG.node.labelHaloWidth;
  context.strokeStyle = halo;
  const placed: { left: number; right: number; top: number; bottom: number }[] = [];
  const kept = nodes.filter((node) => node.keepLabel);
  const drawn = new Set<string>();
  const width = context.canvas.clientWidth;
  const height = context.canvas.clientHeight;
  const pad = MAP_CONFIG.node.labelHaloWidth / 2 + 2;
  const visible = showUnpinned ? kept.concat(nodes.filter((node) => !node.keepLabel)) : kept;
  for (const node of visible) {
    if (!node.label || (node.key !== undefined && drawn.has(node.key))) continue;
    const metrics = context.measureText(node.label);
    const ascent = metrics.actualBoundingBoxAscent + pad;
    const descent = metrics.actualBoundingBoxDescent + pad;
    const maxY = height - descent;
    let x = node.x + node.size + 3;
    let y = node.y + settings.labelSize / 3;
    const pinInView =
      node.keepLabel && node.x >= 0 && node.x <= width && node.y >= 0 && node.y <= height;
    if (pinInView) {
      x = Math.max(
        metrics.actualBoundingBoxLeft + pad,
        Math.min(x, width - metrics.actualBoundingBoxRight - pad),
      );
      y = Math.max(ascent, Math.min(y, maxY));
    }
    const left = x - metrics.actualBoundingBoxLeft - pad;
    const right = x + metrics.actualBoundingBoxRight + pad;
    const overlaps = (baseline: number) =>
      placed.some(
        (box) =>
          left < box.right &&
          right > box.left &&
          baseline - ascent < box.bottom &&
          baseline + descent > box.top,
      );
    if (overlaps(y)) {
      if (!node.keepLabel) continue;
      const step = Math.ceil(ascent + descent);
      for (
        let offset = step;
        pinInView && (y + offset <= maxY || y - offset >= ascent);
        offset += step
      ) {
        if (y + offset <= maxY && !overlaps(y + offset)) {
          y += offset;
          break;
        }
        if (y - offset >= ascent && !overlaps(y - offset)) {
          y -= offset;
          break;
        }
      }
    }
    placed.push({ left, right, top: y - ascent, bottom: y + descent });
    if (node.key !== undefined) drawn.add(node.key);
    context.strokeText(node.label, x, y);
    context.fillStyle = node.color;
    context.fillText(node.label, x, y);
  }
}
