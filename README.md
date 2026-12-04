# [![PAUK — Research papers and the code behind them. A detail of the ITMO co-authorship map, showing authors who share at least five papers.](docs/images/pauk-atlas-archivoblack.png)](https://itmo-nss-team.github.io/PAUK/)

PAUK builds a graph of research papers, the people who wrote them and the software they mention. On the public map of ITMO research, you can start with a department to explore collaborations, open a paper to find its code, or follow a repository back to the studies that used it. You can also run the pipeline on your own selection of papers from OpenAlex.

<p align="center"><a href="https://itmo-nss-team.github.io/PAUK/"><img src="docs/images/open-map.svg" alt="Open the map"></a> <a href="docs/full-run.md"><img src="docs/images/run-pipeline.svg" alt="Run the pipeline"></a> <a href="docs/architecture/neo4j-graph.md"><img src="docs/images/graph-schema.svg" alt="Graph schema"></a></p>

## A walk through the map with FEDOT

Take [FEDOT](https://github.com/aimclub/FEDOT), a framework for automated machine learning. In the map, choose **View the map → Repositories**, type **FEDOT** into **Quick Search**, and select it. Under **Publications**, open *Multi-Objective Evolutionary Design of Composite Data-Driven Models*. Its record links both the framework and the benchmarks used in the study.

[![FEDOT selected on the public map. The right-hand card lists its department, contributors and linked publications.](docs/images/fedot-map.webp)](https://itmo-nss-team.github.io/PAUK/)

Switch to **Authors** to explore co-authorship, or **Publications** to browse papers. The public map masks author names. The cover shows a detail of its co-authorship data: each dot represents an ITMO author, coloured by department, and each line joins two authors with at least five papers together.

## Where the links come from

PAUK looks for repository URLs in OpenAlex abstracts and available PDFs. It keeps the surrounding text and the page where each link occurred. That context helps distinguish a library the authors used from software that implements their work.

In the FEDOT paper, the authors cite DEAP as a library they used to implement their algorithms. On the same page, they identify FEDOT as the framework containing their new method and give its GitHub URL. [Implementation details, p. 4](https://arxiv.org/pdf/2103.01301#page=4) · [Code and data availability, p. 8](https://arxiv.org/pdf/2103.01301#page=8)

```mermaid
flowchart TB
    paper["Multi-Objective Evolutionary Design<br/>of Composite Data-Driven Models"]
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

MongoDB holds the source records and the enriched data. Publishing a group loads it into Neo4j; a snapshot of that graph supplies the interactive map. [Pipeline overview](docs/architecture/overview.md) · [Code link extraction](docs/architecture/pipeline/code-links.md)

## Collect the example paper locally

<p><a href="https://github.com/ITMO-NSS-team/PAUK/actions/workflows/tests.yml"><img src="https://img.shields.io/github/actions/workflow/status/ITMO-NSS-team/PAUK/tests.yml?branch=main&amp;label=tests&amp;style=flat-square&amp;labelColor=202736" alt="Tests on main"></a> <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.12%2B-635382?style=flat-square&amp;labelColor=202736" alt="Python 3.12+"></a> <a href="LICENSE"><img src="https://img.shields.io/badge/license-BSD_3--Clause-414c60?style=flat-square&amp;labelColor=202736" alt="License: BSD 3-Clause"></a></p>

The FEDOT paper above has the OpenAlex ID `W3134621132`. To follow it through the first two stages of the pipeline, install PAUK with [uv](https://docs.astral.sh/uv/) and Python 3.12 or later:

```bash
git clone https://github.com/ITMO-NSS-team/PAUK.git
cd PAUK
uv sync
uv run pauk --help
```

For collection, start MongoDB and set `MONGO_URI`, `MONGO_DB` and your `OPENALEX_API_KEY` in a local `.env` file (see [.env.example](.env.example)). To collect the paper from the map example and prepare its records in MongoDB:

```bash
uv run pauk collect --id W3134621132 --name fedot-example
uv run pauk normalize --group fedot-example
```

To enrich those records, publish them to Neo4j and build a map, follow the [full run guide](docs/full-run.md). It covers API credentials and the staff directory required by the author-name stage.

## Documentation

- [CLI reference](docs/architecture/cli.md) — select a date range, run one enrichment stage, or retry a group.
- [Map and public export](docs/architecture/gui.md) — build the site from a snapshot and see which fields the public version includes.
- [Repository reports](docs/architecture/reports.md) — generate the OSA reports linked from repository cards.
- [Deployment](docs/architecture/deploy.md) — run the lab services and publish a site release.
