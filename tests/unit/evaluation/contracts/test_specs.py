import math
import unittest
from dataclasses import dataclass
from enum import Enum

from template.evaluation.contracts.specs import (
    ContractError,
    TokenLimit,
    canonical_json_bytes,
    canonical_sha256,
)


class ExampleEnum(str, Enum):
    VALUE = "value"


@dataclass(frozen=True)
class ExampleContract:
    value: str
    choices: frozenset[str]
    enum_value: ExampleEnum


class CanonicalSerializationTests(unittest.TestCase):
    def test_mapping_dataclass_set_and_enum_are_stable(self) -> None:
        first = ExampleContract("x", frozenset({"b", "a"}), ExampleEnum.VALUE)
        second = {"choices": {"a", "b"}, "enum_value": "value", "value": "x"}
        first_bytes = canonical_json_bytes(first)
        self.assertEqual(first_bytes, canonical_json_bytes(second))
        self.assertEqual(
            first_bytes,
            b'{"choices":["a","b"],"enum_value":"value","value":"x"}',
        )
        self.assertEqual(canonical_sha256(first), canonical_sha256(second))

    def test_non_finite_float_is_rejected(self) -> None:
        with self.assertRaises(ContractError):
            canonical_json_bytes({"score": math.nan})

    def test_disabled_token_limit_uses_upstream_default(self) -> None:
        self.assertEqual(TokenLimit(False).effective, "upstream_default")
        self.assertEqual(TokenLimit(True, 4096).effective, 4096)
        with self.assertRaises(ContractError):
            TokenLimit(False, 4096)
        with self.assertRaises(ContractError):
            TokenLimit(True, 0)


if __name__ == "__main__":
    unittest.main()
