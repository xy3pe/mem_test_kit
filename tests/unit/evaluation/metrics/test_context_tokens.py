import unittest

from template.evaluation.metrics.context_tokens import count_context_tokens


class ContextTokenTests(unittest.TestCase):
    def test_counts_joined_returned_text_and_rendered_fragments(self):
        measured = count_context_tokens(("alpha", "beta"), ("memory alpha", "memory beta"))
        self.assertEqual(measured["item_count"], 2)
        self.assertGreater(measured["returned_text_tokens"], 0)
        self.assertGreaterEqual(
            measured["answer_context_tokens"],
            measured["returned_text_tokens"],
        )

    def test_empty_rendered_placeholder_has_cost_but_empty_return_does_not(self):
        measured = count_context_tokens((), ("(no memories retrieved)",))
        self.assertEqual(measured["returned_text_tokens"], 0)
        self.assertGreater(measured["answer_context_tokens"], 0)


if __name__ == "__main__":
    unittest.main()
