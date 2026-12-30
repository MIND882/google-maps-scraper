#!/usr/bin/env python3
"""Stand-in for the Go engine binary, used by the P15 driver tests.

It is *not* a mock of ``subprocess``: the driver spawns this with the real flags, reads the
real ``-input`` file, writes real NDJSON to the real ``-results`` path and prints real slog-shaped
JSON to stdout. That is the only way to exercise tailing, batching, process-group termination and
rate-limit classification deterministically, given that this repository cannot reach Google (and
the sandbox has no Go toolchain to build the actual binary with).

Behaviour is selected with ``FAKE_GO_ENGINE_MODE``:

``ok``            stream entries, exit 0
``rate_limited``  log ``status code 429`` per query, no results, exit 0
``consent``       log a consent-redirect failure, no results, exit 0
``crash``         log a panic and exit 3
``hang``          never finish (wall-clock timeout + process-group kill)
``child``         spawn a ``sleep`` child first, to prove ``killpg`` reaches it
``malformed``     emit a truncated JSON line and an entry that fails validation
``partial``       stream a few entries and *then* log 429

The entry objects mirror ``gmaps.Entry``'s marshalled shape exactly where it matters: both the
legacy ``longtitude`` and the corrected ``longitude`` keys are present, and ``Review`` fields keep
their untagged PascalCase names — the two details that would otherwise be invented by a mock.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

MODE = os.environ.get("FAKE_GO_ENGINE_MODE", "ok")
SLEEP_BETWEEN = float(os.environ.get("FAKE_GO_ENGINE_STEP", "0.01"))
COUNT = int(os.environ.get("FAKE_GO_ENGINE_COUNT", "3"))
PIDS_FILE = os.environ.get("FAKE_GO_ENGINE_PIDS", "")


def log(msg: str, **fields: object) -> None:
    record = {"time": "2026-01-01T00:00:00.000Z", "level": "INFO", "msg": msg}
    record.update(fields)
    sys.stdout.write(json.dumps(record) + "\n")
    sys.stdout.flush()


def warn(msg: str, **fields: object) -> None:
    record = {"time": "2026-01-01T00:00:00.000Z", "level": "ERROR", "msg": msg}
    record.update(fields)
    sys.stdout.write(json.dumps(record) + "\n")
    sys.stdout.flush()


def flags(argv: list[str]) -> dict[str, str]:
    """Parse Go-style ``-flag=value`` and ``-flag value`` pairs, tolerating bare booleans."""
    out: dict[str, str] = {}
    index = 0
    while index < len(argv):
        token = argv[index]
        if not token.startswith("-"):
            index += 1
            continue
        name, sep, value = token[1:].partition("=")
        if not sep:
            if index + 1 < len(argv) and not argv[index + 1].startswith("-"):
                value = argv[index + 1]
                index += 1
            else:
                value = "true"
        out[name] = value
        index += 1
    return out


def entry(keyword: str, job_id: str, index: int) -> dict[str, object]:
    return {
        "search_query": keyword,
        "input_id": job_id,
        "link": f"https://www.google.com/maps/place/Cafe+{index}/@19.0,-72.9,17z",
        "cid": f"cid-{index}",
        "title": f"Cafe {index}",
        "categories": ["Cafe"],
        "category": "Cafe",
        "address": f"{index} Street, Mumbai",
        "open_hours": {"Monday": ["9:00 AM - 6:00 PM"]},
        "popular_times": {},
        "web_site": f"https://cafe{index}.example",
        "phone": "+9112345670",
        "plus_code": "7JJJ+2R Mumbai",
        "review_count": 10 + index,
        "review_rating": 4.2,
        "reviews_per_rating": {5: 7},
        "latitude": 19.0 + index / 1000,
        # gmaps.Entry.MarshalJSON emits both spellings; the driver must not trip on it.
        "longtitude": 72.9 + index / 1000,
        "longitude": 72.9 + index / 1000,
        "status": "OPERATIONAL",
        "description": "a test cafe",
        "reviews_link": "",
        "thumbnail": "",
        "timezone": "Asia/Kolkata",
        "price_range": "₹100 - ₹500",
        "data_id": f"0x{index:x}",
        "street_view_url": "",
        "place_id": f"place-{index}",
        "images": [{"title": "front", "image": "https://example.test/1.jpg"}],
        "reservations": [],
        "order_online": [],
        "menu": {"link": "", "source": ""},
        "owner": {"id": "", "name": "", "link": ""},
        "complete_address": {
            "borough": "",
            "street": "1 Street",
            "city": "Mumbai",
            "postal_code": "400001",
            "state": "MH",
            "country": "IN",
        },
        "credit_cards_accepted": ["VISA"],
        "about": [
            {"id": "a1", "name": "Accessibility",
             "options": [{"name": "Step-free", "enabled": True}]},
        ],
        "user_reviews": [
            {
                # Untagged Go fields marshal as PascalCase - a naive parser silently loses these.
                "Name": "Asha",
                "ProfilePicture": "",
                "Rating": 5,
                "Description": "great",
                "Images": [],
                "When": "2 years ago",
                "review_id": "r1",
                "source": "google",
            }
        ],
        "user_reviews_extended": [],
        "emails": ["team@example.test"],
    }


def write_lines(path: str, lines: list[str]) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("".join(lines))
        handle.flush()
        os.fsync(handle.fileno())


def read_queries(path: str) -> list[tuple[str, str]]:
    queries: list[tuple[str, str]] = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            text, sep, ident = line.partition("#!#")
            queries.append((text if sep else line, ident if sep else ""))
    return queries


def main(argv: list[str]) -> int:
    if any(a.lstrip("-") == "version" for a in argv):
        sys.stdout.write("(devel)-deadbeef\n")
        return 0

    parsed = flags(argv)
    dump_path = os.environ.get("FAKE_GO_ENGINE_DUMP", "")
    if dump_path:
        # Lets the driver tests assert what the real binary was handed, without a Go toolchain.
        with open(dump_path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "argv": argv,
                    "input": open(parsed.get("input", ""), encoding="utf-8").read()
                    if parsed.get("input")
                    else "",
                    "disable_telemetry": os.environ.get("DISABLE_TELEMETRY", ""),
                    "browsers_path": os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""),
                },
                handle,
            )
    required = ("input", "results")
    for name in required:
        if name not in parsed:
            sys.stderr.write(f"missing -{name}\n")
            return 2
    if parsed.get("json") != "true":
        sys.stderr.write("the driver must pass -json\n")
        return 2

    queries = read_queries(parsed["input"])
    if not queries:
        sys.stderr.write("no queries found in input\n")
        return 2
    keyword, job_id = queries[0]

    results_path = parsed["results"]
    # Touch the file the way os.Create would, then append line by line.
    with open(results_path, "w", encoding="utf-8"):
        pass

    if MODE == "child":
        # A Chromium-shaped grandchild: killing only the Go process must not leave it alive.
        child = subprocess.Popen(["sleep", "120"])
        if PIDS_FILE:
            with open(PIDS_FILE, "w", encoding="utf-8") as handle:
                handle.write(str(child.pid))
        log("started helper child", pid=child.pid)

    if MODE in {"hang", "child"}:
        # Behave like a wedged browser. "child" first streams a couple of businesses so the
        # timeout path can be checked for *keeping* what already arrived.
        log("starting job", jobid=job_id, job=keyword)
        if MODE == "child":
            for index in range(1, 3):
                write_lines(results_path, [json.dumps(entry(keyword, job_id, index)) + "\n"])
                time.sleep(SLEEP_BETWEEN)
        while True:
            time.sleep(0.05)

    if MODE == "crash":
        # The Go runtime prints a panic to stderr and exits non-zero without results.
        log("job finished", jobid=job_id, status="failed", error="panic while executing job")
        sys.stderr.write("panic: runtime error: invalid memory address\n")
        sys.stderr.flush()
        return 3

    if MODE in {"rate_limited", "consent"}:
        for index, (_text, ident) in enumerate(queries):
            if MODE == "consent":
                warn(
                    "job finished",
                    jobid=ident or f"seed-{index}",
                    status="failed",
                    error="could not convert to goquery document",
                    url="https://consent.google.com/maps?继续",
                )
            else:
                warn(
                    "job finished",
                    jobid=ident or f"seed-{index}",
                    status="failed",
                    error="status code 429",
                    duration="1.2s",
                )
        log("crawl completed", places_found=0)
        return 0

    log("starting job", jobid=job_id, job=keyword)
    emitted = 0
    for index in range(1, COUNT + 1):
        lines = [json.dumps(entry(keyword, job_id, index))]
        if MODE == "malformed" and index == 1:
            lines = ['{"title":"Broken', json.dumps({"unexpected": True})] + lines
        write_lines(results_path, [line + "\n" for line in lines])
        emitted += 1
        log("1 places found", jobid=job_id)
        if MODE == "partial" and emitted >= max(1, COUNT // 2):
            warn("job finished", jobid=job_id, status="failed", error="status code 429")
            log("crawl completed", places_found=emitted)
            return 0
        time.sleep(SLEEP_BETWEEN)

    log("job finished", jobid=job_id, status="success", duration="2.5s")
    log("crawl completed", places_found=emitted)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
