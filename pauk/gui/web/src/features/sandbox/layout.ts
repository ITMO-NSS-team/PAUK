import { shortestPaths, type SandboxTopology } from "./topology";

interface Point {
  x: number;
  y: number;
}

export interface NetworkLayout {
  points: Map<string, Point>;
  width: number;
  height: number;
}

const NODE_GAP = 52;
const COMPONENT_GAP = 40;

function relaxComponent(points: Map<string, Point>, links: SandboxTopology["links"]): void {
  // Bounded work for branch imports. Large components keep the linear layout.
  if (points.size < 4 || points.size > 200) return;
  const nodes = [...points.keys()];
  const positions = [...points.values()];
  const indices = new Map(nodes.map((key, index) => [key, index]));
  const edges: [number, number][] = [];
  for (const [from, key] of nodes.entries()) {
    for (const neighbor of links.get(key)?.keys() ?? []) {
      const to = indices.get(neighbor);
      if (to !== undefined && from < to) edges.push([from, to]);
    }
    const point = positions[from];
    if (point) {
      point.x += Math.cos(from * 2.4) * 9;
      point.y += Math.sin(from * 2.4) * 9;
    }
  }
  for (let step = 0; step < 48; step++) {
    const forces = positions.map(({ x, y }) => ({ x: -0.02 * x, y: -0.02 * y }));
    for (const [i, first] of positions.entries()) {
      const force = forces[i];
      if (!force) continue;
      for (let j = i + 1; j < positions.length; j++) {
        const second = positions[j];
        const other = forces[j];
        if (!second || !other) continue;
        const x = first.x - second.x;
        const y = first.y - second.y;
        const strength = 3400 / Math.max(100, x * x + y * y);
        force.x += x * strength;
        force.y += y * strength;
        other.x -= x * strength;
        other.y -= y * strength;
      }
    }
    for (const [i, j] of edges) {
      const from = positions[i];
      const to = positions[j];
      const source = forces[i];
      const target = forces[j];
      if (!from || !to || !source || !target) continue;
      const x = to.x - from.x;
      const y = to.y - from.y;
      const distance = Math.max(1, Math.hypot(x, y));
      const spring = (0.32 * (distance - 105)) / distance;
      source.x += x * spring;
      source.y += y * spring;
      target.x -= x * spring;
      target.y -= y * spring;
    }
    const limit = 22 * (1 - step / 48);
    for (const [i, point] of positions.entries()) {
      const force = forces[i];
      if (!force) continue;
      const scale = limit / Math.max(limit, Math.hypot(force.x, force.y));
      point.x += force.x * scale;
      point.y += force.y * scale;
    }
  }
}

export function layoutNetwork(
  picked: ReadonlySet<string>,
  links: SandboxTopology["links"],
): NetworkLayout {
  const visited = new Set<string>();
  const components: { points: Map<string, Point>; radius: number }[] = [];
  for (const key of picked) {
    if (visited.has(key)) continue;
    const reachable = shortestPaths(links, [key], picked);
    let center = key;
    let degree = 0;
    for (const member of reachable.keys()) {
      visited.add(member);
      let neighbors = 0;
      for (const neighbor of links.get(member)?.keys() ?? []) {
        if (picked.has(neighbor)) neighbors++;
      }
      if (neighbors > degree) {
        center = member;
        degree = neighbors;
      }
    }

    const levels: string[][] = [];
    const distance = new Map<string, number>();
    for (const [member, previous] of shortestPaths(links, [center], picked)) {
      const depth = previous === null ? 0 : (distance.get(previous) ?? 0) + 1;
      distance.set(member, depth);
      const level = (levels[depth] ??= []);
      level.push(member);
    }
    const points = new Map<string, Point>([[center, { x: 0, y: 0 }]]);
    let radius = 0;
    for (const [index, level] of levels.slice(1).entries()) {
      radius = Math.max(radius + 125, (level.length * NODE_GAP) / (2 * Math.PI));
      for (const [offset, member] of level.entries()) {
        const angle = (2 * Math.PI * offset) / level.length + (index % 2 ? Math.PI / 3 : 0);
        points.set(member, { x: Math.cos(angle) * radius, y: Math.sin(angle) * radius });
      }
    }
    relaxComponent(points, links);
    const extent = Math.max(
      ...[...points.values()].map(({ x, y }) => Math.max(Math.abs(x), Math.abs(y))),
    );
    components.push({ points, radius: extent + (points.size === 1 ? 46 : 90) });
  }

  components.sort((left, right) => right.radius - left.radius);
  const surface = new Map<string, Point>();
  const area = components.reduce(
    (total, { radius }) => total + (2 * radius + COMPONENT_GAP) ** 2,
    0,
  );
  const rowLimit = Math.max(360, Math.sqrt(area) * 1.25);
  let x = 0;
  let y = 0;
  let rowHeight = 0;
  let width = 0;
  for (const { points, radius } of components) {
    const size = radius * 2;
    if (x > 0 && x + size > rowLimit) {
      y += rowHeight + COMPONENT_GAP;
      rowHeight = 0;
      x = 0;
    }
    for (const [key, point] of points) {
      surface.set(key, { x: x + radius + point.x, y: y + radius + point.y });
    }
    width = Math.max(width, x + size);
    rowHeight = Math.max(rowHeight, size);
    x += size + COMPONENT_GAP;
  }
  return { points: surface, width, height: y + rowHeight };
}
