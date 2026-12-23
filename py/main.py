# Copyright © 2026 Anterior <tech@anterior.com>
# SPDX-License-Identifier: AGPL-3.0-only
"""
This walks every file to delete them if they haven't been selected to be
saved by the access logs.  The access logs are pruned with lifecycle
rules, thereby we only have pointers to the last n days of accessed files
in the cache.  I also considered using tags or mtime or object protection
to save objects and maybe use lifecycle to delete the other ones but each
has its own issue.

mtime: Can't update the time or version of an object without doing a
    literal PUT operation

tags: Can only do lifecycle on tags existing or their values.  So we'd
    have to apply the "delete" tag or something to every object and then
    delete it from the ones we want to save and then there's a race
    condition with the lifecycle rule.

object protection: We have to specify for how long to keep it protected.
    Now we have the logs which specify which files to save in the last
    month and then another parameter of how long to keep them? Do we
    check how long it's been in the logs and then compute how much longer
    to save or ??. Complicated and annoying.
"""

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from functools import partial
from typing import Any, TypedDict, NamedTuple
import random  # NOMERGE
import sys

import aioboto3
import types_aiobotocore_s3
from aiobotocore.response import StreamingBody
from types_aiobotocore_s3.service_resource import Bucket, ObjectSummary
from botocore.config import Config

logging.basicConfig(
    # level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger(__name__)

N_WORKERS = 100  # NOMERGE

# NOMERGE
seen_roles_debug: set[str] = set()
previous_logged: set[str] = set()


async def create_worker[P, R](
    fn: Callable[[P], Awaitable[R]],
    q: asyncio.Queue[P],
    update_fn: Callable[[R], None],
) -> None:
    while True:
        try:
            input = await q.get()
        except asyncio.QueueShutDown:
            return
        update_fn(await fn(input))
        q.task_done()


class HasStreamingBody(TypedDict):
    Body: StreamingBody


async def read_obj_lines(obj: HasStreamingBody) -> list[str]:
    async with obj["Body"] as body:
        return (
            (await body.read())
            .decode("utf-8", errors="replace")
            .strip()
            .split("\n")
        )


async def parse_logs_obj(
    key: str,
    s3c: types_aiobotocore_s3.Client,
    bucket: str,
    ignore_roles: set[str],
) -> set[str]:
    resp = await s3c.get_object(Bucket=bucket, Key=key)
    o: set[str] = set()
    for line in await read_obj_lines(resp):
        if len((x := line.split(" ", 9))) <= 8:
            continue
        if (requester := x[5]) == "-" or (obj_key := x[8]) == "-":
            continue
        # ignore the cleaner script iam role and other roles
        if any(role in requester for role in ignore_roles):
            continue
        o.add(obj_key)
    return o


async def del_if_not_whitelisted(
    obj: ObjectSummary,
    save: set[str],
) -> None:
    if obj.key in save:
        return
    # Takes a while to propagate the access logs, so spare everything written
    # in the last day
    if (datetime.now(timezone.utc) - (await obj.last_modified)).days < 1:
        return

    # _ = await obj.delete() # NOMERGE


class ParsedNarinfo(NamedTuple):
    nar_url: str | None
    references: list[str]

# i would instead pass the getter fn by partially applying the bucket name to
# get_object, but the typing is atrocious
async def get_and_parse_narinfo(
    narinfo_name: str,
    s3c: types_aiobotocore_s3.Client,
    bucket: str,
) -> ParsedNarinfo:
    try:
        narinfo = await s3c.get_object(Bucket=bucket, Key=narinfo_name)
    except s3c.exceptions.NoSuchKey:
        return ParsedNarinfo(None, [])
    lines = await read_obj_lines(narinfo)
    nar_url: str | None = None
    references: list[str] = []
    for line in lines:
        if line.startswith("URL: "):
            nar_url = line.removeprefix("URL: ").strip().lstrip("/")
        elif line.startswith("References: "):
            raw_refs = line.removeprefix("References: ").strip().split()
            refs = [f"{ref.split('-', 1)[0]}.narinfo" for ref in raw_refs]
    return lines[1].split("URL: ")[1]


def parse_extra_ignore_roles(extra_ignore_roles: str) -> set[str]:
    match json.loads(extra_ignore_roles):
        case list() as items if all(type(x) is str for x in items):
            return set(items)
        case _:
            raise TypeError("extra_ignore_roles must be a json list of strings")


async def main(
    *,
    cache_logs_name: str,
    cache_name: str,
    logs_key_prefix: str,
    log_level: str,
    role: str,
    extra_ignore_roles: str,
) -> None:
    logger.setLevel(log_level)

    ignore_roles = parse_extra_ignore_roles(extra_ignore_roles) | {role}
    logger.debug(f"roles = {ignore_roles}")

    session = aioboto3.Session()

    s3_config = Config(
        max_pool_connections=N_WORKERS,
        retries={"max_attempts": 5, "mode": "adaptive"},
    )
    s3r: types_aiobotocore_s3.ServiceResource
    s3c: types_aiobotocore_s3.Client
    async with (
        session.resource("s3", config=s3_config) as s3r,
        session.client("s3", config=s3_config) as s3c,
    ):

        # 1a. get logs phase including binaries to whitelist, and narinfo to
        # whitelist and follow
        logs_out: set[str] = set()
        parse_q: asyncio.Queue[str] = asyncio.Queue(maxsize=N_WORKERS)

        logger.debug(f"running")  # NOMERGE

        async def enqueue_parse() -> None:
            paginator = s3c.get_paginator("list_objects_v2")
            async for page in paginator.paginate(
                Bucket=cache_logs_name, Prefix=logs_key_prefix
            ):
                for item in page.get("Contents", []):
                    if key := item.get("Key"):
                        await parse_q.put(key)
            parse_q.shutdown()

        _ = await asyncio.gather(
            enqueue_parse(),
            *(
                create_worker(
                    fn=partial(
                        parse_logs_obj,
                        s3c=s3c,
                        bucket=cache_logs_name,
                        ignore_roles=ignore_roles,
                    ),
                    q=parse_q,
                    update_fn=logs_out.update,
                )
                for _ in range(N_WORKERS)
            ),
        )
        # This debug log and the similar ones below are fairly unconventional.
        # They are closer to TRACE or print debugging, but still useful for
        # now.  Can't all be one log because it will overrun the allowed log
        # message size.
        # logger.debug("logs_out=")
        # for log in logs_out:
        #     logger.debug(log)
        logger.debug(f"{len(logs_out)=}")

        logger.debug(f"full {seen_roles_debug=}")  # NOMERGE

        # 1b. follow narinfo files and add to whitelist
        nar_out: set[str] = set()
        nar_q: asyncio.Queue[str] = asyncio.Queue(maxsize=N_WORKERS)

        async def enqueue_nar() -> None:
            for narinfo in filter(lambda e: ".narinfo" in e, logs_out):
                await nar_q.put(narinfo)
            nar_q.shutdown()

        def update_fn_nar(parsed: str | None) -> None:
            if parsed is not None:
                nar_out.add(parsed)

        _ = await asyncio.gather(
            enqueue_nar(),
            *(
                create_worker(
                    fn=partial(
                        get_and_parse_narinfo, s3c=s3c, bucket=cache_name
                    ),
                    q=nar_q,
                    update_fn=update_fn_nar,
                )
                for _ in range(N_WORKERS)
            ),
        )

        save = nar_out | logs_out
        logger.debug(f"{len(save)=}")
        save.add("nix-cache-info")

        # 2. deletion phase, saving whitelisted files
        cache = await s3r.Bucket(cache_name)
        delete_q: asyncio.Queue[ObjectSummary] = asyncio.Queue(
            maxsize=N_WORKERS
        )

        async def enqueue_delete() -> None:
            async for x in cache.objects.filter(Prefix=""):
                await delete_q.put(x)
            delete_q.shutdown()

        _ = await asyncio.gather(
            enqueue_delete(),
            *(
                create_worker(
                    fn=partial(del_if_not_whitelisted, save=save),
                    q=delete_q,
                    update_fn=lambda _: None,  # nop
                )
                for _ in range(N_WORKERS)
            ),
        )


def aws_lambda(*args: str, **kwargs: dict[str, Any]) -> None:
    asyncio.run(
        main(
            cache_logs_name=os.environ["CACHE_LOGS_NAME"],
            cache_name=os.environ["CACHE_NAME"],
            log_level=os.environ["LOG_LEVEL"],
            logs_key_prefix=os.environ["LOGS_KEY_PREFIX"],
            role=os.environ["ROLE"],
            extra_ignore_roles=os.environ["EXTRA_IGNORE_ROLES"],
        )
    )


if __name__ == "__main__":
    aws_lambda()
