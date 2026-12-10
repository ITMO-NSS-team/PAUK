import type { Settings } from "sigma/settings";
import type { NodeDisplayData, PartialButFor } from "sigma/types";
import { MAP_CONFIG } from "../core/config";

export type LabelNode = PartialButFor<NodeDisplayData, "x" | "y" | "size" | "label" | "color">;

export function drawNodeLabels(
  context: CanvasRenderingContext2D,
  nodes: LabelNode[],
  settings: Settings,
  halo: string,
): void {
  context.font = `${settings.labelWeight} ${settings.labelSize}px ${settings.labelFont}`;
  context.lineJoin = "round";
  context.lineWidth = MAP_CONFIG.node.labelHaloWidth;
  context.strokeStyle = halo;
  const placed: { left: number; right: number; top: number; bottom: number }[] = [];
  for (const node of nodes) {
    if (!node.label) continue;
    const x = node.x + node.size + 3;
    const y = node.y + settings.labelSize / 3;
    const metrics = context.measureText(node.label);
    const pad = MAP_CONFIG.node.labelHaloWidth / 2 + 2;
    const left = x - metrics.actualBoundingBoxLeft - pad;
    const right = x + metrics.actualBoundingBoxRight + pad;
    const top = y - metrics.actualBoundingBoxAscent - pad;
    const bottom = y + metrics.actualBoundingBoxDescent + pad;
    if (
      placed.some(
        (box) => left < box.right && right > box.left && top < box.bottom && bottom > box.top,
      )
    )
      continue;
    placed.push({ left, right, top, bottom });
    context.strokeText(node.label, x, y);
    context.fillStyle = node.color;
    context.fillText(node.label, x, y);
  }
}
