# [![PAUK — Research papers and the code behind them. A detail of the ITMO co-authorship map, showing authors who share at least five papers.](docs/images/pauk-atlas-archivoblack.png)](https://itmo-nss-team.github.io/PAUK/)

PAUK builds a graph of research papers, the people who wrote them and the software they mention. On the public map of ITMO research, you can start with a department to explore collaborations, open a paper to find its code, or follow a repository back to the studies that used it. You can also run the pipeline on your own selection of papers from OpenAlex.

<p align="center"><a href="https://itmo-nss-team.github.io/PAUK/"><img src="docs/images/open-map.svg" alt="Open the map"></a> <a href="#run-the-full-pipeline"><img src="docs/images/run-pipeline.svg" alt="Run the pipeline"></a> <a href="docs/architecture/neo4j-graph.md"><img src="docs/images/graph-schema.svg" alt="Graph schema"></a></p>

## Explore the research map

The map has three views: **Authors**, **Publications** and **Repositories**. Use Authors to explore co-authorship within and across departments. Open a paper or a repository to follow its links to the other views. Map labels use surnames and initials when available. Cards and search support full names. Private contact and service fields are excluded from the public build.

For example, find [FEDOT](https://github.com/aimclub/FEDOT), an automated machine learning framework, in the **Repositories** view. Under **Publications**, open the 2021 paper shown below. Its card links to both the framework and the benchmarks used in the study.

<a href="https://itmo-nss-team.github.io/PAUK/">
  <picture>
    <source media="(max-width: 600px)" srcset="docs/images/research-map-mobile.webp">
    <img src="docs/images/research-map.webp" alt="Two views of PAUK: the co-authorship map grouped by ITMO department, and the repository map focused on FEDOT and its neighbours. The linked paper is Multi-Objective Evolutionary Design of Composite Data-Driven Models (2021).">
  </picture>
</a>

## Where the links come from

PAUK [extracts repository URLs](docs/architecture/pipeline/code-links.md) from OpenAlex abstracts and available PDFs. It keeps the surrounding text and the page where each link occurred. That context helps distinguish a library the authors used from software that implements their work.

The example paper [cites DEAP](https://arxiv.org/pdf/2103.01301#page=4) as a library the authors used and [links to FEDOT](https://arxiv.org/pdf/2103.01301#page=8) as the framework where they implemented their method.

```mermaid
flowchart TB
    paper["FEDOT paper<br/>Polonskaia et al., 2021"]
    dep["DEAP<br/>Third-party library"]
    repo["FEDOT<br/>Authors’ implementation"]

    paper -. "cites ref. 25" .-> dep
    paper -->|MENTIONS_LINK| repo
    repo ==>|IMPLEMENTS| paper

    classDef publication fill:#192132,stroke:#8493aa,color:#fff
    classDef dependency fill:#192132,stroke:#8493aa,color:#fff,stroke-dasharray:4 3
    classDef implementation fill:#302746,stroke:#ae92ff,stroke-width:2px,color:#fff
    class paper publication
    class dep dependency
    class repo implementation
    linkStyle 2 stroke:#a182eb,stroke-width:3px
```

The dotted arrow shows a citation in the paper. The solid arrows are PAUK graph edges: the paper points to the URL it mentions, and the repository points back to the paper it implements.

The [PAUK pipeline](docs/architecture/overview.md) stores source records and enriched data in MongoDB. Publishing a group loads its records into Neo4j. The interactive map reads a snapshot of that graph.

## Collect the example paper locally

<p><a href="https://github.com/ITMO-NSS-team/PAUK/actions/workflows/tests.yml"><img src="https://img.shields.io/github/actions/workflow/status/ITMO-NSS-team/PAUK/tests.yml?branch=main&amp;label=tests&amp;style=flat-square&amp;labelColor=202736" alt="Tests on main"></a> <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.12%2B-635382?style=flat-square&amp;labelColor=202736" alt="Python 3.12+"></a> <a href="LICENSE"><img src="https://img.shields.io/badge/license-BSD_3--Clause-414c60?style=flat-square&amp;labelColor=202736" alt="License: BSD 3-Clause"></a></p>

The paper above has the OpenAlex ID `W3134621132`. To follow it through the first two stages of the pipeline, install PAUK with [uv](https://docs.astral.sh/uv/) and Python 3.12 or later:

```bash
git clone https://github.com/ITMO-NSS-team/PAUK.git
cd PAUK
uv sync
uv run pauk --help
```

Start MongoDB and set `MONGO_URI` and `MONGO_DB` in a local `.env` file (see [.env.example](.env.example)). To collect the paper from the map example and prepare its records in MongoDB:

```bash
uv run pauk collect --id W3134621132 --name fedot-example
uv run pauk normalize --group fedot-example
```

After `normalize`, you can inspect the paper and its authors in MongoDB.

## Run the full pipeline

Start Neo4j alongside MongoDB and configure API access as described in the [full run guide](docs/full-run.md).

For example, take a week of ITMO publications from OpenAlex. `pauk run` collects, normalizes and enriches the records in MongoDB. Pass the same group name to `publish graph` to load them into Neo4j.

```bash
uv run pauk run --from 2025-03-01 --to 2025-03-07 --name itmo-week
uv run pauk publish graph --group itmo-week
```

Export a snapshot of the entire Neo4j graph and build the map from it. The local web server requires Node.js and npm.

```bash
uv run pauk cache export
uv run pauk gui build
cd pauk/gui/web
npm ci
npm run dev
```

Open the local URL printed by Vite to explore the map.

## Documentation

- [CLI reference](docs/architecture/cli.md) — select a date range, run one enrichment stage, or retry a group.
- [Repository similarity](docs/architecture/cli.md#similarity-build) — build a map with links based on Qwen3 embeddings of repository metadata and README text.
- [Map and public export](docs/architecture/gui.md) — build the site from a snapshot and see which fields the public version includes.
- [Repository reports](docs/architecture/reports.md) — generate the OSA reports linked from repository cards.
- [Deployment](docs/architecture/deploy.md) — run the lab services and publish a site release.
