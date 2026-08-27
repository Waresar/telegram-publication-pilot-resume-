"""Command-line entrypoint for the pilot."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import replace
from typing import Any, Sequence

from .config import Settings
from .db import initialize
from .errors import PilotError
from .http_api import serve
from .service import PilotService
from .transports import build_transport
from .worker import DEFAULT_RETRY_DELAYS, JobWorker


def _print(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pilot",
        description="Telegram publication pilot (stdlib + SQLite)",
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("PILOT_DATABASE", "pilot.db"),
        help="SQLite path (default: PILOT_DATABASE or ./pilot.db)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("init-db", help="create or migrate the SQLite schema")

    server_parser = subparsers.add_parser("serve", help="run the JSON HTTP API")
    server_parser.add_argument("--host", default=None)
    server_parser.add_argument("--port", type=int, default=None)
    server_parser.add_argument("--secret", default=None)

    create_parser = subparsers.add_parser("create-post", help="create an idempotent draft")
    create_parser.add_argument("--chat-id", required=True)
    create_parser.add_argument("--text", required=True)
    create_parser.add_argument("--idempotency-key", required=True)

    approve_parser = subparsers.add_parser("approve", help="approve a draft and enqueue it")
    approve_parser.add_argument("--post-id", required=True)
    approve_parser.add_argument("--actor", required=True)
    approve_parser.add_argument("--idempotency-key", required=True)

    show_parser = subparsers.add_parser("show-post", help="print one post")
    show_parser.add_argument("--post-id", required=True)

    jobs_parser = subparsers.add_parser("list-jobs", help="print queued and completed jobs")
    jobs_parser.add_argument("--limit", type=int, default=100)

    worker_parser = subparsers.add_parser("worker", help="deliver due jobs")
    worker_parser.add_argument("--once", action="store_true", help="process at most one due job")
    worker_parser.add_argument("--transport", choices=("dry-run", "telegram"), default=None)
    worker_parser.add_argument("--poll-interval", type=float, default=1.0)
    worker_parser.add_argument("--lease-seconds", type=float, default=300.0)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        settings = Settings.from_env()
        settings = replace(settings, database_path=args.db)

        if args.command == "init-db":
            initialize(settings.database_path)
            _print({"database": settings.database_path, "initialized": True})
            return 0

        initialize(settings.database_path)
        service = PilotService(settings.database_path)
        if args.command == "create-post":
            post, replayed = service.create_post(
                chat_id=args.chat_id,
                text=args.text,
                idempotency_key=args.idempotency_key,
            )
            _print({"post": post, "idempotent_replay": replayed})
            return 0
        if args.command == "approve":
            approval, job, replayed = service.approve_post(
                post_id=args.post_id,
                actor=args.actor,
                idempotency_key=args.idempotency_key,
                source="cli",
            )
            _print({"approval": approval, "job": job, "idempotent_replay": replayed})
            return 0
        if args.command == "show-post":
            _print({"post": service.get_post(args.post_id)})
            return 0
        if args.command == "list-jobs":
            _print({"jobs": service.list_jobs(limit=args.limit)})
            return 0
        if args.command == "serve":
            settings = replace(
                settings,
                host=args.host if args.host is not None else settings.host,
                port=args.port if args.port is not None else settings.port,
                pilot_secret=(
                    args.secret
                    if args.secret is not None
                    else settings.pilot_secret
                ),
            )
            serve(settings)
            return 0
        if args.command == "worker":
            if args.poll_interval <= 0:
                parser.error("--poll-interval must be positive")
            if args.lease_seconds <= 0:
                parser.error("--lease-seconds must be positive")
            transport_name = args.transport or settings.transport
            transport = build_transport(
                transport_name,
                telegram_token=settings.telegram_token,
                timeout_seconds=settings.telegram_timeout_seconds,
            )
            worker = JobWorker(
                settings.database_path,
                transport,
                retry_delays=DEFAULT_RETRY_DELAYS,
                lease_seconds=args.lease_seconds,
            )
            if args.once:
                _print(worker.run_once())
                return 0
            try:
                while True:
                    result = worker.run_once()
                    if result["processed"]:
                        _print(result)
                    else:
                        time.sleep(args.poll_interval)
            except KeyboardInterrupt:
                return 0

        parser.error("unknown command")
    except PilotError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0
