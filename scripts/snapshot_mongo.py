"""Write prepared collections out as Extended JSON, one file per collection.

The rollback point for anything that rewrites prepared data, and the input the
rehearsal stand loads (`rehearsal_up.sh` runs mongoimport over these files).
Extended JSON (`bson.json_util`) is read natively by mongoimport, so dates and
ObjectIds survive the trip.

Reads only. Point it at a database with --uri; without one it uses the
configured connection, which for this checkout is the server.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from bson import json_util
from pymongo import MongoClient

from pauk.settings import settings
from pauk.storage.mongo import get_mongo_client
from pauk.storage.publication_text import TEXT_BUCKET

# What the harvest writes, plus what the stand reads: without publications,
# departments and organizations a rehearsal creates every author fresh.
DEFAULT = ("publications", "persons", "departments", "organizations",
           "repositories", "repo_links", "github_profiles", "identity_keys",
           "pdfs", "review_pairs", "graph_overrides", "migration_state",
           f"{TEXT_BUCKET}.files", f"{TEXT_BUCKET}.chunks")


def dump(db, name: str, out: Path, compress: bool) -> dict:
    path = out / (f"{name}.jsonl.gz" if compress else f"{name}.jsonl")
    digest = hashlib.sha256()
    count = 0
    with gzip.open(path, "wb") if compress else path.open("wb") as handle:
        for doc in db[name].find({}):
            line = (json_util.dumps(doc, ensure_ascii=False) + "\n").encode()
            digest.update(line)
            handle.write(line)
            count += 1
    return {"collection": name, "documents": count, "file": path.name,
            "bytes": path.stat().st_size, "sha256_of_content": digest.hexdigest()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--uri", help="override the configured MongoDB connection")
    parser.add_argument("--db", default=settings.mongo_db)
    parser.add_argument("--collections", nargs="*", default=list(DEFAULT))
    parser.add_argument("--gzip", action="store_true", help="compress (mongoimport cannot read these)")
    args = parser.parse_args()

    client = MongoClient(args.uri) if args.uri else get_mongo_client(settings)
    try:
        db = client[args.db]
        args.out.mkdir(parents=True, exist_ok=True)
        report = [dump(db, name, args.out, args.gzip) for name in args.collections]
        # Read the address while the client is still open; it is unavailable
        # once closed, and the manifest needs to name the source.
        host = client.address[0] if client.address else None
    finally:
        client.close()

    manifest = {"created_at": datetime.now(UTC).isoformat(), "database": args.db,
                "host": host, "collections": report}
    (args.out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    for row in report:
        print(f"  {row['collection']:<18} {row['documents']:>7} docs  {row['bytes']/1e6:>8.1f} MB")
    print(f"manifest: {args.out / 'manifest.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
