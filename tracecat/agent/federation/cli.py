"""Operator CLI for LLM workload identity RS256 signing keys.

Run with the API environment::

    python -m tracecat.agent.federation.cli status
    python -m tracecat.agent.federation.cli stage
    python -m tracecat.agent.federation.cli promote
    python -m tracecat.agent.federation.cli retire [--kid KID]
    python -m tracecat.agent.federation.cli rewrap [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Awaitable, Callable, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.exceptions import FederationSigningKeyError
from tracecat.agent.federation.keys import (
    clear_signing_key_cache,
    list_signing_key_statuses,
    promote_staged_signing_key,
    retire_signing_key,
    rewrap_signing_keys,
    stage_signing_key,
)
from tracecat.db.engine import (
    get_async_engine,
    get_async_session_bypass_rls_context_manager,
)

type _CommandHandler = Callable[[AsyncSession, argparse.Namespace], Awaitable[int]]


async def _cmd_status(session: AsyncSession, _args: argparse.Namespace) -> int:
    for status, kid, wrap_id in await list_signing_key_statuses(session):
        print(f"{status:9s} {kid} (wrap={wrap_id})")
    return 0


async def _cmd_stage(session: AsyncSession, _args: argparse.Namespace) -> int:
    key = await stage_signing_key(session)
    await session.commit()
    print(f"staged {key.kid}")
    return 0


async def _cmd_promote(session: AsyncSession, _args: argparse.Namespace) -> int:
    key = await promote_staged_signing_key(session)
    await session.commit()
    print(f"active {key.kid}")
    return 0


async def _cmd_retire(session: AsyncSession, args: argparse.Namespace) -> int:
    retired = await retire_signing_key(session, kid=args.kid)
    await session.commit()
    print(f"retired {', '.join(retired) if retired else 'none'}")
    return 0


async def _cmd_rewrap(session: AsyncSession, args: argparse.Namespace) -> int:
    rewrapped, current = await rewrap_signing_keys(session, dry_run=args.dry_run)
    if args.dry_run:
        print(f"would rewrap {rewrapped}, already current {current}")
    else:
        await session.commit()
        print(f"rewrapped {rewrapped}, already current {current}")
    return 0


async def _dispatch(args: argparse.Namespace) -> int:
    handler: _CommandHandler = args.func
    try:
        async with get_async_session_bypass_rls_context_manager() as session:
            return await handler(session, args)
    except (FederationSigningKeyError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        clear_signing_key_cache()
        await get_async_engine().dispose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tracecat.agent.federation.cli",
        description=(
            "Manage LLM workload identity RS256 signing keys (stage -> promote -> retire, "
            "or rewrap after rotating TRACECAT__LLM_FEDERATION_KEYRING). Orgs that pasted "
            "a key set with Copy JWKS must paste the updated JWKS after stage and before promote."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    status_parser = sub.add_parser(
        "status", help="List persisted signing keys and their status."
    )
    status_parser.set_defaults(func=_cmd_status)

    stage_parser = sub.add_parser(
        "stage", help="Generate and publish a staged replacement key."
    )
    stage_parser.set_defaults(func=_cmd_stage)

    promote_parser = sub.add_parser(
        "promote", help="Promote the staged key to active (prior -> retiring)."
    )
    promote_parser.set_defaults(func=_cmd_promote)

    retire_parser = sub.add_parser(
        "retire", help="Retire retiring key(s) and erase their stored key material."
    )
    retire_parser.add_argument("--kid", default=None, help="Specific retiring kid.")
    retire_parser.set_defaults(func=_cmd_retire)

    rewrap_parser = sub.add_parser(
        "rewrap",
        help="Re-wrap and re-authenticate active/staged/retiring keys under current_key_id.",
    )
    rewrap_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report counts without writing changes.",
    )
    rewrap_parser.set_defaults(func=_cmd_rewrap)

    args = parser.parse_args(argv)
    return asyncio.run(_dispatch(args))


if __name__ == "__main__":
    raise SystemExit(main())
