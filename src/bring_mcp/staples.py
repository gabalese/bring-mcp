"""Staple items, and a command that adds the missing ones to the list (no LLM involved).

Each account has its own staples; the command goes through every account the server knows.

Run it from cron, e.g. every Saturday at 9:00:
    0 9 * * 6  docker exec bring-mcp python -m bring_mcp.staples
"""

import asyncio
import os
import sys

from bring_api import BringItemOperation
from bring_api.exceptions import BringException

from .accounts import OWNER, Accounts
from .bring_client import BringClient, find, join_spec, merge_spec, normalize
from .store import Store, db_path


def _key(subject: str) -> str:
    return "default" if subject == OWNER else subject  # "default": the key used before accounts existed


def get_staples(store: Store, subject: str = OWNER) -> list[dict[str, str]]:
    return (store.get("staples", _key(subject)) or {}).get("items", [])


def set_staples(store: Store, items: list[dict[str, str]], subject: str = OWNER) -> None:
    store.put("staples", _key(subject), {"items": items})


async def add_missing_staples(
    client: BringClient, store: Store, list_name: str | None = None, subject: str = OWNER
) -> dict:
    list_uuid, name = await client.resolve_list(list_name)
    to_buy, _ = await client.items(list_uuid)
    changes: dict[str, dict] = {}  # one per item: staples "whole milk" and "skimmed milk" are both Milk
    for staple in get_staples(store, subject):
        if find(to_buy, staple["name"]):
            continue
        item_id, qualifier, _ = await client.resolve(list_uuid, staple["name"])
        if find(to_buy, item_id):
            continue
        key, spec = normalize(item_id), join_spec(qualifier, staple.get("spec", ""))
        if key in changes:
            changes[key]["spec"] = merge_spec(changes[key]["spec"], spec)
        else:
            changes[key] = {"itemId": item_id, "spec": spec, "uuid": None}
    await client.apply(list_uuid, list(changes.values()), BringItemOperation.ADD)
    return {"list": name, "added": [c["itemId"] for c in changes.values()]}


async def _main() -> int:
    store = Store(db_path())
    owner = BringClient.from_env() if os.environ.get("BRING_EMAIL") or not store.keys("account") else None
    accounts = Accounts(store, owner)
    failed = 0
    try:
        for subject in accounts.subjects():
            if not get_staples(store, subject):
                continue
            who = "" if subject == OWNER else f"{subject}, "
            try:
                result = await add_missing_staples(accounts.client(subject), store, subject=subject)
            except (BringException, ValueError) as e:
                failed += 1
                print(f"{who}error: {e}", file=sys.stderr)
            else:
                print(f"{who}{result['list']}: {', '.join(result['added']) or 'nothing to add'}")
    finally:
        await accounts.close()
    return 1 if failed else 0


def main() -> None:
    sys.exit(asyncio.run(_main()))


if __name__ == "__main__":
    main()
