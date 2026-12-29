import type { GraphData, UnweightedEdge } from "../../contracts/graph";
import { edgePairKey, indexByKey } from "../../core/data";

const RELATIONS = {
  all_edges: "authorship",
  repo_pub_edges: "implementation",
  repo_author_edges: "contribution",
  coauth_edges: "coauthors",
  pub_edges: "sharedAuthors",
  repo_edges: "relatedRepos",
} as const;

export type Relation = (typeof RELATIONS)[keyof typeof RELATIONS];

export function buildSandboxTopology(data: GraphData) {
  const nodes = indexByKey(data);
  const links = new Map<string, Map<string, Relation>>();

  function connect(from: string, to: string, relation: Relation): void {
    let neighbors = links.get(from);
    if (!neighbors) {
      neighbors = new Map();
      links.set(from, neighbors);
    }
    neighbors.set(to, relation);
  }

  for (const [table, relation] of Object.entries(RELATIONS)) {
    const edges: UnweightedEdge[] | undefined = data[table as keyof typeof RELATIONS];
    for (const { s, t } of edges ?? []) {
      if (s === t || !nodes.has(s) || !nodes.has(t)) continue;
      connect(s, t, relation);
      connect(t, s, relation);
    }
  }

  const repoEdges = new Map(data.repo_edges.map((edge) => [edgePairKey(edge.s, edge.t), edge]));
  function repoEdge(from: string, to: string) {
    return repoEdges.get(edgePairKey(from, to));
  }

  return { nodes, links, repoEdge };
}

export type SandboxTopology = ReturnType<typeof buildSandboxTopology>;

export function shortestPaths(
  links: SandboxTopology["links"],
  starts: Iterable<string>,
  allowed?: ReadonlySet<string>,
) {
  const previous = new Map<string, string | null>();
  const queue = [...new Set(starts)];
  for (const key of queue) previous.set(key, null);

  for (const from of queue) {
    for (const to of links.get(from)?.keys() ?? []) {
      if (previous.has(to) || (allowed && !allowed.has(to))) continue;
      previous.set(to, from);
      queue.push(to);
    }
  }
  return previous;
}

export function pathTo(previous: ReadonlyMap<string, string | null>, target: string): string[] {
  if (!previous.has(target)) return [];
  const path = [target];
  for (let key = previous.get(target); key != null; key = previous.get(key)) path.push(key);
  return path.reverse();
}
