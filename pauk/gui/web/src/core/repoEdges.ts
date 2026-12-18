import type { Edge, RepoEdgeSignal } from "../contracts/graph";
import { t, type Lang } from "./i18n";

export const REPO_EDGE_SIGNALS: readonly RepoEdgeSignal[] = [
  "pub",
  "person",
  "coauthor",
  "owner",
  "semantic",
];

export const DEFAULT_REPO_SIGNALS: Readonly<Record<RepoEdgeSignal, boolean>> = {
  pub: true,
  person: true,
  coauthor: true,
  owner: true,
  semantic: false,
};

/** Filters apply to exported pairs; they never rerank pairs or move nodes. */
export function repoEdgeVisible(edge: Edge, enabled = DEFAULT_REPO_SIGNALS): boolean {
  return !edge.via?.length || edge.via.some((reason) => enabled[reason]);
}

export function isSemanticOnly(edge: Pick<Edge, "via">): boolean {
  return !!edge.via?.length && edge.via.every((reason) => reason === "semantic");
}

/** The same explanation is used on hover and on the selected edge. */
export function describeRepoEdge(edge: Edge, lang: Lang, enabled = DEFAULT_REPO_SIGNALS): string {
  const reasons = [...new Set(edge.via ?? [])].map(
    (reason) =>
      `${t(`filter.repo.${reason}`, lang)}${enabled[reason] ? "" : ` (${t("edge.disabled", lang)})`}`,
  );
  const description = reasons.join(" · ") || t("edge.unknownReason", lang);
  return edge.semantic_score === undefined
    ? description
    : `${description} · cosine ${edge.semantic_score.toFixed(3)}`;
}
