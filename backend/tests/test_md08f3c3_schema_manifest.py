"""R2 regression: no loss of duplicate schema records or mismatch detection."""
import json
from collections import Counter

import pytest

from scripts.md08f3c3_schema_manifest import parse_manifest, duplicate_keys, manifest_differences

A, B, C = "a"*64, "b"*64, "c"*64
KEY = ("constraint", "example.same_name")


def manifest(*rows):
    return parse_manifest("\n".join(json.dumps(list(row)) for row in rows))


def test_order_independence_and_duplicate_keys_with_distinct_definitions():
    x, y = (*KEY,A), (*KEY,B)
    before = manifest(x,y,x)
    after = manifest(y,x,x)
    assert before == Counter({x:2,y:1})
    assert duplicate_keys(before) == [(*KEY,3)]
    assert manifest_differences(before,after) == []


def test_missing_identical_duplicate_is_not_hidden():
    x = (*KEY,A)
    assert manifest_differences(manifest(x,x),manifest(x)) == [(*x,2,1)]


def test_added_identical_duplicate_is_not_hidden():
    x = (*KEY,A)
    assert manifest_differences(manifest(x),manifest(x,x)) == [(*x,1,2)]


def test_same_key_count_but_changed_definition_fails():
    x,y,z = (*KEY,A),(*KEY,B),(*KEY,C)
    assert manifest_differences(manifest(x,y),manifest(x,z)) == [(*y,1,0),(*z,0,1)]


def test_missing_and_added_objects_fail_even_with_same_digest():
    x,y = (*KEY,A),("index","example_idx",A)
    assert manifest_differences(manifest(x),manifest(y)) == [(*x,1,0),(*y,0,1)]


def test_unique_records_remain_unique():
    x,y = (*KEY,A),("trigger","example.guard",A)
    assert duplicate_keys(manifest(x,y)) == []


@pytest.mark.parametrize("row",[
    [], ["relation","name"], ["relation","name",A,1],
    ["unknown","name",A], ["relation","",A],
    ["relation",None,A], ["relation","name",None],
    ["relation","name","x"*64], ["relation","name","a"*63],
    ["relation","name","A"*64], {"kind":"relation"},
    [[], "name", A],
])
def test_malformed_manifest_rejected(row):
    with pytest.raises(ValueError,match="F3C3_INVALID_SCHEMA_MANIFEST_ROW"):
        parse_manifest(json.dumps(row))


def test_empty_manifest_rejected():
    with pytest.raises(ValueError,match="F3C3_EMPTY_SCHEMA_MANIFEST"):
        parse_manifest("")


def test_invalid_json_rejected():
    with pytest.raises(ValueError):
        parse_manifest("not-json")
