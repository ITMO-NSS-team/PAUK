import type { AuthorNode } from "../../contracts/graph";
import { nodeLabel } from "../../core/data";
import { isNodeShown } from "../../map/build";
import { authorSearchTerms } from "../search";
import { createNodeListTab } from "./nodeListTab";

export const authorsTab = createNodeListTab<AuthorNode>({
  items: (data) => data.authors,
  visible: (author, state, data) => isNodeShown(data, author, state.filters),
  compare: (a, b) => b.pubs_count - a.pubs_count,
  label: (author, state) => nodeLabel(author, state.lang),
  searchTerms: authorSearchTerms,
  meta: (author) => String(author.pubs_count),
});
