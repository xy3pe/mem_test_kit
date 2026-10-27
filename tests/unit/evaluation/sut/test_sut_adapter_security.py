import unittest

from jiuwen_memory.common.security import RequestSecurityContext
from jiuwen_memory.common.type_def import Scope

from template.evaluation.sut.harness import SUTAdapter


def _security_method(*, security: RequestSecurityContext) -> None:
    return None


class SUTAdapterSecurityTests(unittest.TestCase):
    def test_security_context_is_trusted_and_uses_target_scope(self) -> None:
        scope = Scope(org="eval", user="sample-1")

        kwargs = SUTAdapter.security_kwargs(_security_method, scope)

        security = kwargs["security"]
        self.assertIsInstance(security, RequestSecurityContext)
        self.assertTrue(security.has_valid_origin())
        self.assertEqual(security.actor, scope)


if __name__ == "__main__":
    unittest.main()
