#!/usr/bin/env python3
"""Print a diagnostic approval fingerprint from non-secret endpoint fields."""

from __future__ import annotations

import argparse

from app.services.diagnostic_scratch import endpoint_fingerprint


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--provider", required=True, choices=("postgres", "mss", "mcscop", "databricks")
    )
    parser.add_argument("--host", help="PostgreSQL host")
    parser.add_argument("--port", default="5432", help="PostgreSQL port")
    parser.add_argument("--database", help="PostgreSQL database")
    parser.add_argument("--workspace-url", help="Databricks workspace URL")
    parser.add_argument("--endpoint", help="MSS or MCS-COP Foundry endpoint URL")
    args = parser.parse_args()
    credentials = {
        "host": args.host or "",
        "port": args.port,
        "database": args.database or "",
        "workspace_url": args.workspace_url or "",
        "endpoint": args.endpoint or "",
    }
    try:
        print(endpoint_fingerprint(args.provider, credentials))
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
