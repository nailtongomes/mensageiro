"""Máscara e remontagem dos campos protegidos (D-36)."""

from mensageiro.hashing import encode_payload
from mensageiro.sensitive import MASK, merge, split


def test_split_and_merge_roundtrip_preserves_key_order():
    payload = {"z": 1, "verify_code": "s", "data": {"cpf": "1", "id": 2, "deep": {"x": [1]}}}
    masked, values = split(payload, ["verify_code", "data.cpf", "data.deep"])
    assert masked == {"z": 1, "verify_code": MASK, "data": {"cpf": MASK, "id": 2, "deep": MASK}}
    assert values == {"verify_code": "s", "data.cpf": "1", "data.deep": {"x": [1]}}
    assert payload["verify_code"] == "s"  # não altera o original
    assert encode_payload(merge(masked, values)) == encode_payload(payload)


def test_missing_or_non_object_paths_are_ignored():
    payload = {"a": [1, {"b": 2}], "c": "texto"}
    masked, values = split(payload, ["a.b", "c.d", "nao"])
    assert masked is payload and values is None
    assert split(payload, None) == (payload, None)
    assert split(payload, []) == (payload, None)


def test_overlapping_paths_mask_the_parent():
    payload = {"data": {"cpf": "1", "id": 2}}
    masked, values = split(payload, sorted(["data.cpf", "data"]))
    assert masked == {"data": MASK}
    assert merge(masked, values) == payload


def test_non_string_values_are_restored_with_their_type():
    payload = {"n": 10, "b": False, "z": None}
    masked, values = split(payload, ["n", "b", "z"])
    assert masked == {"n": MASK, "b": MASK, "z": MASK}
    assert merge(masked, values) == payload
