"""`pauk admin ...`: editing the graph from the shell.

Every operation the panel offers is reachable here. This module only parses
arguments, names the actor and prints the result; validation and writes belong
to `pauk.graph.mutations`.
"""

from __future__ import annotations

import getpass
import json
import logging
import os
from contextlib import suppress

from fastapi import HTTPException
from pymongo.database import Database

from pauk.admin import decisions, feed
from pauk.admin.auth import ROLES, AuthError, create_user, list_users, set_active
from pauk.graph import prune
from pauk.graph.audit import actor_context, audited_client
from pauk.graph.mutations import (
    NODE_FIELDS,
    NODE_SCALAR_FIELDS,
    RELATIONSHIPS,
    MutationError,
    NotFound,
    create_node,
    create_relationship,
    delete_node,
    delete_relationship,
    merge_nodes,
    normalize_fields,
    read_node,
    read_relationship,
    restore_node,
    snapshot_fields,
    snapshot_relationships,
    update_node,
)
from pauk.graph.overrides import (
    CREATE,
    DELETE,
    IMPLEMENTATION_RELATIONSHIP,
    LINK,
    MENTION_RELATIONSHIP,
    VERSION_RELATIONSHIP,
    DecisionWriteConflict,
    active_decision_query,
    active_overrides,
    apply_overrides,
    deactivate_override,
    deactivate_relationship_override,
    mention_repository_id,
    original_node_fields,
    override_generation,
    persist_decision,
    record_override,
    record_relationship_override,
    refresh_merged_person,
    relationship_override_id,
    restore_implementation_deletion,
    restore_mention_deletion,
    save_implementation_edit,
)
from pauk.graph.version_repair import try_apply_version_override_locked, version_mutation_lock
from pauk.jobs.locks import Busy, held
from pauk.jobs.models import GRAPH
from pauk.jobs.worker import POLL_SECONDS as WORKER_POLL
from pauk.jobs.worker import Worker
from pauk.settings import Settings
from pauk.storage.prepared import REVISIONS, trim_revisions

logger = logging.getLogger("pauk.admin")


def _parse_value(raw: str):
    """Parse a `--set` value as JSON, falling back to a plain string.

    So `stars_num=10` stores a number while a name or URL stays text.
    """
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _parse_assignments(pairs: list[str] | None, *, label: str | None = None) -> dict:
    fields = {}
    for pair in pairs or []:
        name, separator, value = pair.partition("=")
        if not separator:
            raise SystemExit(f"--set expects field=value, got {pair!r}")
        name = name.strip()
        parsed = _parse_value(value)
        scalar = NODE_SCALAR_FIELDS.get(label, {}).get(name) if label else None
        if scalar and scalar[0] is str and parsed is not None and not isinstance(parsed, str):
            parsed = value
        fields[name] = parsed
    return fields


def add_parser(subparsers) -> None:
    """Register `pauk admin` and its subcommands."""
    parser = subparsers.add_parser("admin", help="edit the graph by hand")
    parser.add_argument("--actor", default=None,
                        help="who is making the change; recorded in the audit log "
                             "(default: the OS user or numeric UID)")
    commands = parser.add_subparsers(dest="admin_command", required=True)

    node = commands.add_parser("node", help="nodes").add_subparsers(
        dest="node_command", required=True)

    show = node.add_parser("show", help="print a node's properties")
    show.add_argument("label", choices=sorted(NODE_FIELDS))
    show.add_argument("id")

    create = node.add_parser("create", help="add a node the pipeline does not know")
    create.add_argument("label", choices=sorted(NODE_FIELDS))
    create.add_argument("id")
    create.add_argument("--set", dest="assignments", action="append", metavar="FIELD=VALUE")
    create.add_argument("--note", default=None, help="why the record was added")
    create.add_argument("--once", action="store_true",
                        help="create without claiming it; a prune will then treat the "
                             "record as a leftover")

    node_set = node.add_parser("set", help="change fields on a node")
    node_set.add_argument("label", choices=sorted(NODE_FIELDS))
    node_set.add_argument("id")
    node_set.add_argument("--set", dest="assignments", action="append", metavar="FIELD=VALUE",
                          required=True)
    node_set.add_argument("--expect-updated-at", default=None,
                          help="refuse the write if the node changed since this timestamp")
    node_set.add_argument("--note", default=None, help="why the change was made")
    node_set.add_argument("--once", action="store_true",
                          help="write to the graph without recording an override; the next "
                               "publish will overwrite it")

    node_delete = node.add_parser("delete", help="remove a node")
    node_delete.add_argument("label", choices=sorted(NODE_FIELDS))
    node_delete.add_argument("id")
    node_delete.add_argument("--cascade", action="store_true",
                             help="delete its relationships too; without this a connected "
                                  "node is left alone")
    node_delete.add_argument("--note", default=None, help="why the node was removed")
    node_delete.add_argument("--once", action="store_true",
                             help="delete without a tombstone; the next publish recreates it")

    relationship = commands.add_parser("rel", help="relationships").add_subparsers(
        dest="rel_command", required=True)
    for name, help_text in (("add", "connect two nodes"), ("delete", "disconnect two nodes")):
        rel = relationship.add_parser(name, help=help_text)
        rel.add_argument("src_label")
        rel.add_argument("rel_type")
        rel.add_argument("tgt_label")
        rel.add_argument("src_id")
        rel.add_argument("tgt_id")
        if name == "add":
            rel.add_argument("--set", dest="assignments", action="append", metavar="FIELD=VALUE")
            rel.add_argument("--note", default=None, help="why the link was added")
            rel.add_argument("--once", action="store_true",
                             help="link without claiming it; a prune will then treat the "
                                  "link as a leftover")
        else:
            rel.add_argument("--note", default=None, help="why the link was removed")
            rel.add_argument("--once", action="store_true",
                             help="unlink without recording it; the next publish restores the link")

    merge = commands.add_parser(
        "merge", help="fold a duplicate node into the node it duplicates (irreversible)")
    merge.add_argument("label", choices=sorted({"Person", "Publication", "Repository"}))
    merge.add_argument("duplicate_id")
    merge.add_argument("canonical_id")
    merge.add_argument("--yes", action="store_true",
                       help="skip the confirmation prompt")

    overrides = commands.add_parser(
        "overrides", help="manual decisions kept so a publish cannot undo them").add_subparsers(
        dest="overrides_command", required=True)
    overrides.add_parser("list", help="show the manual edits in force")
    overrides.add_parser("apply", help="reapply them to the graph")
    undo = overrides.add_parser("undo", help="stop applying one, keeping the record of it")
    undo.add_argument("label", choices=sorted(NODE_FIELDS))
    undo.add_argument("id")
    undo_rel = overrides.add_parser(
        "undo-rel", help="withdraw a manual deletion and restore IMPLEMENTS immediately")
    for argument in ("src_label", "rel_type", "tgt_label", "src_id", "tgt_id"):
        undo_rel.add_argument(argument)

    commands.add_parser("schema", help="list the labels, fields and relationships that can be edited")

    graph_prune = commands.add_parser(
        "prune", help="remove from the graph what the prepared rows no longer ask for")
    graph_prune.add_argument(
        "--apply", action="store_true",
        help="remove them; without it the list is printed and nothing changes")
    graph_prune.add_argument(
        "--limit", type=int, default=20,
        help="how many of each kind to print (default: 20)")

    trim = commands.add_parser(
        "trim", help="shorten the two histories that only ever grow: the change "
                     "feed and the archive of replaced rows")
    trim.add_argument(
        "--keep-days", type=int, default=feed.KEEP_DAYS,
        help=f"how much history to keep (default: {feed.KEEP_DAYS})")
    trim.add_argument(
        "--apply", action="store_true",
        help="delete them; without it the counts are printed and nothing changes")

    serve = commands.add_parser("serve", help="run the panel's web server")
    serve.add_argument("--host", default="0.0.0.0", help="address to listen on (default: 0.0.0.0)")
    serve.add_argument("--port", type=int, default=8505, help="port to listen on (default: 8505)")

    worker = commands.add_parser(
        "worker", help="perform the scheduled runs, one at a time")
    worker.add_argument("--once", action="store_true",
                        help="take at most one job and exit, instead of waiting for more")
    worker.add_argument("--poll", type=float, default=WORKER_POLL,
                        help=f"seconds to wait on an empty queue (default: {WORKER_POLL:g})")
    worker.add_argument("--name", default=None,
                        help="how this worker is recorded on the jobs it takes "
                             "(default: host:pid)")

    user = commands.add_parser("user", help="panel accounts").add_subparsers(
        dest="user_command", required=True)
    user_add = user.add_parser("add", help="create an account")
    user_add.add_argument("login")
    user_add.add_argument("--role", choices=ROLES, default="editor")
    user.add_parser("list", help="show the accounts")
    for name, help_text in (("disable", "block an account and end its sessions"),
                            ("enable", "let a blocked account back in")):
        toggle = user.add_parser(name, help=help_text)
        toggle.add_argument("login")


def _print_schema() -> None:
    print("Labels and editable fields:")
    for label in sorted(NODE_FIELDS):
        print(f"  {label}")
        print(f"    {', '.join(sorted(NODE_FIELDS[label]))}")
    print("\nRelationships:")
    for source, rel_type, target in sorted(RELATIONSHIPS):
        print(f"  ({source})-[:{rel_type}]->({target})  target matched by "
              f"{RELATIONSHIPS[(source, rel_type, target)]}")


def _default_actor() -> str:
    """Identify the OS user, including container UIDs without a passwd entry."""
    try:
        return f"user:{getpass.getuser()}"
    except (KeyError, OSError):
        return f"user:uid-{os.getuid()}"


def run(args, config: Settings, db: Database | None) -> None:
    """Execute one `pauk admin` command.

    Args:
        args: Parsed arguments.
        config: Settings, for the Neo4j connection and the audit path.
        db: Mongo database the audit feed is written to. None for `schema`,
            which touches no database at all.
    """
    if args.admin_command == "schema":
        _print_schema()
        return

    # Accounts live in Mongo alone: no graph connection, nothing to audit.
    if args.admin_command == "user":
        _run_user(args, db)
        return

    # Both histories are Mongo collections; the graph is untouched.
    if args.admin_command == "trim":
        _run_trim(args, db)
        return

    if args.admin_command == "serve":
        _run_serve(args)
        return

    # The worker opens its own connections per job: one held for hours dies.
    if args.admin_command == "worker":
        _run_worker(args, config, db)
        return

    actor = args.actor or _default_actor()
    client = audited_client(config, db)
    try:
        with actor_context(actor, source="admin-cli"):
            if args.admin_command == "prune":
                _run_prune(args, client, db)
            else:
                _dispatch(args, client, db, actor)
    except MutationError as error:
        raise SystemExit(str(error)) from None
    except HTTPException as error:
        raise SystemExit(str(error.detail)) from None
    finally:
        client.close()


def _run_serve(args) -> None:
    """Serve the panel with the same log lines as the rest of PAUK.

    uvicorn is told to leave logging alone, so its access and error loggers
    reach the handlers `configure_logging` installed.
    """
    import uvicorn

    uvicorn.run("pauk.admin.app:build", factory=True, host=args.host, port=args.port, log_config=None)


def _run_worker(args, config: Settings, db: Database) -> None:
    """Perform scheduled runs until asked to stop.

    A separate process from the panel, so restarting the web service does not
    cut a collection run in half.
    """
    worker = Worker(config=config, db=db, name=args.name or "",
                    poll_seconds=args.poll)
    if args.once:
        if not worker.run_once():
            print("nothing queued")
        return
    worker.run_forever()


def _run_prune(args, client, db: Database) -> None:
    """Bring the graph back to what the prepared rows describe.

    Lists by default; deleting needs `--apply`. The comparison and removal
    happen under the graph lock (see `prune.run`).
    """
    try:
        plan = prune.run(client, db, args.apply)
    except Busy as error:
        raise SystemExit(str(error)) from None
    for label, ids in sorted(plan.nodes.items()):
        print(f"{label}: {len(ids)} record(s) no row explains")
        for node_id in ids[:args.limit]:
            print(f"    {node_id}")
        if len(ids) > args.limit:
            print(f"    ... and {len(ids) - args.limit} more")
    for (src_label, rel_type, tgt_label), pairs in sorted(plan.edges.items()):
        print(f"({src_label})-[:{rel_type}]->({tgt_label}): {len(pairs)} link(s) no row asks for")
        for src_id, tgt_id in pairs[:args.limit]:
            print(f"    {src_id} -> {tgt_id}")
        if len(pairs) > args.limit:
            print(f"    ... and {len(pairs) - args.limit} more")
    if plan.kept_by_hand:
        print(f"kept: {plan.kept_by_hand} added by hand and claimed as a decision")
    if plan.folding:
        print(f"kept: {plan.folding} id(s) the next publish folds into another record")
    if not plan.total():
        print("the graph matches the prepared rows")
        return
    if not args.apply:
        print(f"\n{plan.total()} in all; nothing removed, pass --apply to remove them")
        return
    print(f"\nremoved {plan.removed['pruned_relationships']} link(s) "
          f"and {plan.removed['pruned_nodes']} record(s)")


def _run_trim(args, db: Database) -> None:
    """Keep the two growing histories (change feed, revision archive) bounded.

    Counts by default; cutting needs `--apply`.
    """
    cutoff = feed.older_than(args.keep_days)
    entries = feed.trim(db, cutoff, apply=args.apply)
    versions = trim_revisions(db, cutoff, apply=args.apply)
    if not args.apply:
        print(f"older than {args.keep_days} days (before {cutoff[:10]}):")
        print(f"    change feed:      {entries['audit_matched']} of {feed.count(db)}")
        print(f"    replaced rows:    {versions['revisions_matched']} of "
              f"{db[REVISIONS].count_documents({})}")
        print("nothing removed; pass --apply to remove them")
        return
    print(f"removed {entries['audit_removed']} feed entr(y/ies) "
          f"and {versions['revisions_removed']} archived version(s)")


def _run_user(args, db: Database) -> None:
    """Manage the accounts that can log into the panel.

    The password is read from a prompt, never an argument, which would land in
    the shell history and `ps`.
    """
    if args.user_command == "add":
        password = getpass.getpass(f"password for {args.login}: ")
        if password != getpass.getpass("repeat: "):
            raise SystemExit("passwords do not match")
        try:
            created = create_user(db, args.login, password, role=args.role)
        except AuthError as error:
            raise SystemExit(str(error)) from None
        # The stored login, not the typed one: logins are lowercased on the way in.
        print(f"created {created['_id']} ({args.role})")
    elif args.user_command == "list":
        rows = list_users(db)
        if not rows:
            print("no accounts yet; add one with `pauk admin user add <login>`")
        for row in rows:
            state = "active" if row.get("active") else "blocked"
            print(f"  {row['_id']:<20} {row.get('role', '?'):<8} {state}")
    else:
        wanted = args.user_command == "enable"
        if not set_active(db, args.login, wanted):
            raise SystemExit(f"no such user: {args.login}")
        print(f"{args.login} is now {'active' if wanted else 'blocked'}")


def _dispatch(args, client, db, actor: str) -> None:
    if args.admin_command == "node":
        _run_node(args, client, db, actor)
    elif args.admin_command == "rel":
        _run_relationship(args, client, db, actor)
    elif args.admin_command == "overrides":
        _run_overrides(args, client, db)
    else:
        _run_merge(args, client, db)


def _run_node(args, client, db, actor: str) -> None:
    if args.node_command == "show":
        print(json.dumps(read_node(client, args.label, args.id),
                         ensure_ascii=False, indent=2, default=str))
    elif args.node_command == "create":
        fields = _parse_assignments(args.assignments, label=args.label)
        node = create_node(client, args.label, args.id, fields)
        # Claimed, not reapplied: a prune would take it for a leftover.
        if db is not None and not args.once:
            persist_decision(
                undo=lambda: delete_node(client, args.label, args.id),
                write=lambda: record_override(db, args.label, args.id, CREATE, fields, actor=actor,
                                              note=args.note or ""))
        logger.info("created %s %s%s", args.label, args.id,
                    "" if db is not None and not args.once else " (not recorded as a decision)")
        print(json.dumps(node, ensure_ascii=False, indent=2, default=str))
    elif args.node_command == "set":
        node = _set_fields(args, client, db, actor)
        print(json.dumps(node, ensure_ascii=False, indent=2, default=str))
    else:
        _delete(args, client, db, actor)


def _set_fields(args, client, db, actor: str) -> dict:
    """Change fields, and remember the decision so a publish cannot undo it.

    The edit is also kept as an override with the automatic value it replaces,
    so the conflict screen can show what the source now claims. The graph is
    written first because it is the step that can be refused.
    """
    fields = _parse_assignments(args.assignments, label=args.label)
    before = read_node(client, args.label, args.id)
    fields = normalize_fields(args.label, fields, current=before)
    generation = (override_generation(db, args.label, args.id)
                  if db is not None and not args.once else None)
    # Graph first: it is the step that can be refused.
    expected = args.expect_updated_at
    if "github_accounts" in fields and expected is None:
        expected = before["updated_at"]
    if db is not None and not args.once:
        original = original_node_fields(db, args.label, before, fields)
    node = update_node(client, args.label, args.id, fields, expected_updated_at=expected)
    if db is not None and not args.once:
        persist_decision(
            undo=lambda: update_node(client, args.label, args.id, {name: before.get(name) for name in fields},
                                     expected_updated_at=node["updated_at"], from_snapshot=True),
            write=lambda: record_override(db, args.label, args.id, "set", fields, actor=actor,
                                          note=args.note or "", auto_value=original,
                                          graph_updated_at=node["updated_at"], expected_generation=generation))
    logger.info("updated %s %s%s", args.label, args.id,
                "" if db is not None and not args.once else " (not recorded as an override)")
    return node


def _delete(args, client, db, actor: str) -> None:
    """Remove a node, and tombstone it so publishing does not bring it back."""
    # Snapshot first: afterwards there is nothing left to read.
    snapshot = read_node(client, args.label, args.id)
    kept = snapshot_fields(args.label, snapshot)
    relationships = (snapshot_relationships(client, args.label, args.id, snapshot)
                     if args.cascade and db is not None and not args.once else [])
    removed = delete_node(client, args.label, args.id, cascade=args.cascade)
    if db is not None and not args.once:
        def undo():
            restore_node(client, args.label, args.id, kept)
            for relationship in relationships:
                create_relationship(client, **relationship)

        persist_decision(undo=undo,
                         write=lambda: record_override(db, args.label, args.id, "delete", actor=actor,
                                                       note=args.note or "", snapshot=kept))
    logger.info("deleted %d node(s)", removed)


def _undo_implementation(client: object, db: Database, repo: str, paper: str) -> None:
    """Undo an implementation deletion with the same version check as the panel."""
    document_id = relationship_override_id(*IMPLEMENTATION_RELATIONSHIP, repo, paper)
    row = db.graph_overrides.find_one({"_id": document_id, "op": DELETE, "active": True})
    if row is None:
        raise SystemExit("no override recorded for that relationship")
    undo_change = None
    # Older CLI deletions could record an empty snapshot even when no edge existed.
    if "edge_was_absent" in row or row.get("snapshot") or row.get("applied_suggestion_ids") or row.get("restore_link"):
        try:
            undo_change = restore_implementation_deletion(client, db, row)
        except NotFound:
            logger.info("implementation endpoint gone; withdrawing the deletion without recreating the edge")

    def withdraw() -> None:
        if not deactivate_relationship_override(
            db, *IMPLEMENTATION_RELATIONSHIP, repo, paper, only_op=DELETE, expected_write_id=row.get("write_id") or "",
        ):
            raise DecisionWriteConflict("the relationship decision changed")

    decisions.record_change(undo=undo_change or (lambda: None), write=withdraw)
    print("implementation deletion withdrawn")


def _undo_mention(client: object, db: Database, paper: str, target: str) -> None:
    """Withdraw a repository mention deletion, restoring a manually added edge first."""
    repo = mention_repository_id(client, MENTION_RELATIONSHIP, target)
    keys = [repo, target] if repo else [target]
    selector = active_decision_query(db)
    for key in keys:
        row = db.graph_overrides.find_one({
            "_id": relationship_override_id(*MENTION_RELATIONSHIP, paper, key), "op": DELETE, **selector,
        })
        if row:
            break
    if not row and not repo:
        matches = list(db.graph_overrides.find({
            **selector, "src_id": paper, "target_id": target, "op": DELETE, "mention_repository_id": {"$exists": True},
        }).limit(2))
        if len(matches) == 1:
            row = matches[0]
            key = row["mention_repository_id"]
    if not row:
        raise SystemExit("no override recorded for that relationship")
    try:
        undo = restore_mention_deletion(client, db, row) if row.get("mention_repository_id") else None
    except NotFound:
        if row.get("restore_link") or (row.get("snapshot") or {}).get("manual_evidence"):
            raise
        undo = None

    def withdraw() -> None:
        if not deactivate_relationship_override(
            db, *MENTION_RELATIONSHIP, paper, key, only_op=DELETE, expected_write_id=row.get("write_id") or "",
        ):
            raise DecisionWriteConflict("the relationship decision changed")

    decisions.record_change(undo=undo or (lambda: None), write=withdraw)
    print("mention deletion withdrawn")


def _run_overrides(args, client, db) -> None:
    if db is None:
        raise SystemExit("overrides live in MongoDB; none is configured")
    if args.overrides_command == "list":
        rows = active_overrides(db)
        if not rows:
            print("no active overrides")
        for row in rows:
            if row.get("kind") == "rel":
                what = (f"unlink ({row['src_label']} {row['src_id']})-[:{row['rel_type']}]->"
                        f"({row['tgt_label']} {row['target_id']})")
            else:
                parts = [f"{k}={v!r}" for k, v in (row.get("fields") or {}).items()]
                parts.extend(f"{k}+={v!r}" for k, v in (row.get("append_fields") or {}).items() if v)
                what = f"{row['op']}  {', '.join(parts)}"
            print(f"{row['_id']}  {what}  by {row['actor']}"
                  f"{'  — ' + row['note'] if row.get('note') else ''}")
    elif args.overrides_command == "undo":
        try:
            with decisions.node_undo_lock(db, args.label, args.id) as version:
                withdrawn = deactivate_override(db, args.label, args.id, expected_write_id=version)
        except DecisionWriteConflict:
            raise SystemExit("override changed during undo, check the current decision and retry") from None
        if withdrawn:
            print(f"override for {args.label} {args.id} switched off; "
                  f"run `pauk admin overrides apply` or republish to restore the automatic value")
        else:
            raise SystemExit(f"no override recorded for {args.label} {args.id}")
    elif args.overrides_command == "undo-rel":
        triple = (args.src_label, args.rel_type, args.tgt_label)
        if triple == IMPLEMENTATION_RELATIONSHIP:
            with held(db, GRAPH):
                _undo_implementation(client, db, args.src_id, args.tgt_id)
            return
        if triple == VERSION_RELATIONSHIP:
            document_id = relationship_override_id(*triple, args.src_id, args.tgt_id)
            row = db.graph_overrides.find_one({"_id": document_id})
            if row is None or (not row.get("active") and not row.get("version_undo_intent")):
                raise SystemExit("no override recorded for that relationship")
            token = row.get("version_undo_from") if row.get("version_undo_intent") else row.get("write_id") or ""
            outcome = decisions.undo_version_deletion(
                client, db, args.src_id, args.tgt_id, document_id,
                lambda: deactivate_relationship_override(db, *triple, args.src_id, args.tgt_id,
                                                         only_op=DELETE, expected_write_id=token),
                expected_write_id=token,
            )
            print("version decision saved; reconciliation pending" if outcome == "pending"
                  else "version deletion withdrawn and reconciled")
            return
        if triple == MENTION_RELATIONSHIP:
            with held(db, GRAPH, best_effort_release=True):
                _undo_mention(client, db, args.src_id, args.tgt_id)
            return
        if deactivate_relationship_override(db, *triple, args.src_id, args.tgt_id, only_op=DELETE):
            print(f"({args.src_label} {args.src_id})-[:{args.rel_type}]->"
                  f"({args.tgt_label} {args.tgt_id}) will be rebuilt by the next publish")
        else:
            raise SystemExit("no override recorded for that relationship")
    else:
        with held(db, GRAPH):
            result = apply_overrides(client, db)
        print(", ".join(f"{key}={value}" for key, value in result.items()))


def _run_relationship(args, client, db, actor: str) -> None:
    triple = (args.src_label, args.rel_type, args.tgt_label)
    if triple == VERSION_RELATIONSHIP and db is None:
        raise SystemExit("IS_VERSION writes require MongoDB for GRAPH locking, including --once")
    with version_mutation_lock(db, triple):
        _run_relationship_locked(args, client, db, actor)
        if (triple == VERSION_RELATIONSHIP and not args.once
                and try_apply_version_override_locked(client, db, args.src_id, args.tgt_id)):
            print("decision saved; version reconciliation is pending in the worker")


def _run_relationship_locked(args, client, db, actor: str) -> None:
    """The version-specific caller holds GRAPH across reads, persistence and compensation."""
    fields = _parse_assignments(args.assignments) if args.rel_command == "add" else {}
    if (args.src_label, args.rel_type, args.tgt_label) == IMPLEMENTATION_RELATIONSHIP:
        save_implementation_edit(
            client, db, args.src_id, args.tgt_id, linked=args.rel_command == "add",
            actor=actor, note=args.note or "", fields=fields, once=args.once,
        )
        return
    before = None
    repo_id = None
    if db is not None and not args.once:
        triple = (args.src_label, args.rel_type, args.tgt_label)
        repo_id = mention_repository_id(client, triple, args.tgt_id)
        if triple == MENTION_RELATIONSHIP and not repo_id and "://" not in args.tgt_id:
            raise SystemExit("MENTIONS_LINK requires the current repository URL")
        with suppress(NotFound):
            before = read_relationship(client, args.src_label, args.rel_type, args.tgt_label, args.src_id, args.tgt_id)

    def undo():
        if before is not None and args.rel_command == "add":
            properties = {name: before.get(name) for name in before.keys() | fields.keys()
                          if name not in ("created_at", "updated_at")}
            match_prop = RELATIONSHIPS[(args.src_label, args.rel_type, args.tgt_label)]
            # Reusing upsert would preserve merged flags and leave newly added properties.
            restored = client.set_relationship_properties_batch(
                args.src_label, args.tgt_label, args.rel_type, [(args.src_id, args.tgt_id, properties)], match_prop)
            if not restored:
                raise NotFound("the relationship disappeared before rollback")
        elif before is not None:
            create_relationship(client, args.src_label, args.rel_type, args.tgt_label, args.src_id, args.tgt_id, before)
        else:
            delete_relationship(client, args.src_label, args.rel_type, args.tgt_label, args.src_id, args.tgt_id)

    if args.rel_command == "add":
        # Claimed, not reapplied: a prune would take it for a leftover.
        create_relationship(client, args.src_label, args.rel_type, args.tgt_label,
                            args.src_id, args.tgt_id, fields)
        if db is not None and not args.once:
            persist_decision(undo=undo,
                             write=lambda: record_relationship_override(
                                 db, args.src_label, args.rel_type, args.tgt_label,
                                 args.src_id, args.tgt_id, op=LINK, actor=actor, note=args.note or "",
                                 mention_repository_id=repo_id))
        logger.info("linked (%s %s)-[:%s]->(%s %s)%s", args.src_label, args.src_id,
                    args.rel_type, args.tgt_label, args.tgt_id,
                    "" if db is not None and not args.once else " (not recorded as a decision)")
        return

    # Deletion needs remembering: the same row rebuilds the edge on a publish.
    removed = delete_relationship(client, args.src_label, args.rel_type, args.tgt_label,
                                  args.src_id, args.tgt_id)
    if db is not None and not args.once:
        persist_decision(undo=undo,
                         write=lambda: record_relationship_override(
                             db, args.src_label, args.rel_type, args.tgt_label, args.src_id, args.tgt_id,
                             actor=actor, note=args.note or "", snapshot=before, mention_repository_id=repo_id))
    logger.info("removed %d relationship(s)%s", removed,
                "" if db is not None and not args.once else " (not recorded as an override)")


def _run_merge(args, client, db) -> None:
    # Not reversible: only a pair answered in the review queue can be split back apart.
    if not args.yes:
        answer = input(
            f"Merge {args.label} {args.duplicate_id} into {args.canonical_id}?\n"
            "The duplicate and its relationships are removed, and nothing here "
            "puts them back. [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            raise SystemExit("cancelled")
    if args.label == "Person" and db is not None:
        try:
            with held(db, GRAPH):
                removed = merge_nodes(client, args.label, args.duplicate_id, args.canonical_id)
                refresh_merged_person(client, db, args.canonical_id)
        except Busy as error:
            raise SystemExit(str(error)) from None
    else:
        removed = merge_nodes(client, args.label, args.duplicate_id, args.canonical_id)
    logger.info("merged %d node(s) into %s", removed, args.canonical_id)
