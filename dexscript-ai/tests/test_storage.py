import tempfile
import unittest
from pathlib import Path

from dexscript_ai.storage import ProjectStore


class ProjectStoreTests(unittest.TestCase):
    def test_save_list_and_read_project(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ProjectStore(Path(temp_dir) / "test.db")
            project_id = store.save("Sample script", "code", "Write-Output 'hello'")
            self.assertGreater(project_id, 0)
            projects = store.list_projects()
            self.assertEqual(len(projects), 1)
            self.assertEqual(projects[0]["name"], "Sample script")
            self.assertEqual(store.get(project_id)["content"], "Write-Output 'hello'")


if __name__ == "__main__":
    unittest.main()
