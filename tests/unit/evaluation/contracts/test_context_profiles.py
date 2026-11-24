import unittest

from template.evaluation.contracts.benchmark import ContextProfile
from template.evaluation.contracts.specs import ContractError, canonical_sha256


class ContextProfileTests(unittest.TestCase):
    def test_profile_identity_is_normalized_and_hashable(self):
        profile = ContextProfile("32k", "chat_history_32k_link", 32768, "32K")
        self.assertEqual(profile.profile_id, "32k")
        self.assertEqual(canonical_sha256(profile), canonical_sha256(profile))

    def test_profile_rejects_uppercase_and_invalid_token_budget(self):
        with self.assertRaises(ContractError):
            ContextProfile("32K", "history", 32768)
        with self.assertRaises(ContractError):
            ContextProfile("full", "history", 0)


if __name__ == "__main__":
    unittest.main()
