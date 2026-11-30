import unittest

from template.evaluation.contracts.specs import ContractError
from template.evaluation.contracts.sut import SearchRequest


class SUTContractTests(unittest.TestCase):
    def test_search_requires_frozen_top_n_range(self):
        with self.assertRaises(ContractError):
            SearchRequest(
                store_id="a" * 64,
                query_id="q",
                retrieval_execution_id="r",
                question="question",
                top_n=201,
            )

    def test_search_does_not_clamp(self):
        request = SearchRequest(
            store_id="a" * 64,
            query_id="q",
            retrieval_execution_id="r",
            question="question",
            top_n=200,
        )
        self.assertEqual(request.top_n, 200)


if __name__ == "__main__":
    unittest.main()
