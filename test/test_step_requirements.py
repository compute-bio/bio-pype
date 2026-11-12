import unittest

from pype.utils.pipeline import PipelineItem


class _FakeSnippet:
    def requirements(self):
        return {"ncpu": 4, "mem": "8gb", "gpu": 1}


class TestStepRequirements(unittest.TestCase):
    def test_step_requirements_keep_snippet_and_merge(self):
        item = PipelineItem(
            {
                "name": "fake",
                "type": "batch_snippet",
                "arguments": [],
                "requirements": {"ncpu": 32, "mem": "96gb"},
            },
            pype_snippets_modules={"fake": _FakeSnippet()},
        )
        self.assertIsNotNone(item.snippet)
        self.assertEqual(item.requirements, {"ncpu": 32, "mem": "96gb", "gpu": 1})


if __name__ == "__main__":
    unittest.main()
