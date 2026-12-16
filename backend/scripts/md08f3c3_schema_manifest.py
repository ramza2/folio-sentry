"""Strict, OID-independent multiset comparison for synthetic schema manifests.

A display key need not be unique. Preserve every (kind, key, digest) and its
multiplicity; never overwrite, deduplicate or ignore mismatches.
"""
from collections import Counter
import json
import re

KINDS = frozenset({"relation", "column", "index", "constraint", "routine", "trigger"})
SHA256 = re.compile(r"[0-9a-f]{64}")


def parse_manifest(output):
    counts = Counter()
    for line in output.splitlines():
        row = json.loads(line)
        if (type(row) is not list or len(row) != 3
                or type(row[0]) is not str or row[0] not in KINDS
                or type(row[1]) is not str or not row[1]
                or type(row[2]) is not str or not SHA256.fullmatch(row[2])):
            raise ValueError("F3C3_INVALID_SCHEMA_MANIFEST_ROW")
        counts[tuple(row)] += 1
    if not counts:
        raise ValueError("F3C3_EMPTY_SCHEMA_MANIFEST")
    return counts


def duplicate_keys(manifest):
    keys = Counter()
    for (kind, key, _digest), count in manifest.items():
        keys[kind, key] += count
    return [(kind, key, count) for (kind, key), count in sorted(keys.items())
            if count > 1]


def manifest_differences(before, after):
    return [(kind, key, digest, before[kind, key, digest], after[kind, key, digest])
            for kind, key, digest in sorted(before.keys() | after.keys())
            if before[kind, key, digest] != after[kind, key, digest]]
