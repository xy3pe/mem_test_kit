"""Unit tests for ``SUTAdapter.security_kwargs`` dispatch."""

from __future__ import annotations

import unittest

import pytest

from mem_eval.sut.harness import SUTAdapter


def _legacy_method(*, identity: object) -> None:
    del identity


def _security_method(*, security: object) -> None:
    del security


class SUTAdapterSecurityTests(unittest.TestCase):
    def test_legacy_signature_uses_identity_kwarg(self) -> None:
        scope = {"org": "eval", "user": "sample-1"}
        kwargs = SUTAdapter.security_kwargs(_legacy_method, scope)
        self.assertEqual(kwargs, {"identity": scope})

    def test_security_context_is_trusted_and_uses_target_scope(self) -> None:
        pytest.importorskip("jiuwen_memory")
        from jiuwen_memory.common.security import RequestSecurityContext
        from jiuwen_memory.common.type_def import Scope

        scope = Scope(org="eval", user="sample-1")
        kwargs = SUTAdapter.security_kwargs(_security_method, scope)
        security = kwargs["security"]
        self.assertIsInstance(security, RequestSecurityContext)
        self.assertTrue(security.has_valid_origin())
        self.assertEqual(security.actor, scope)


if __name__ == "__main__":
    unittest.main()
