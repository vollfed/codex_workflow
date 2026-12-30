"""Проверки состава, версии и воспроизводимости ZIP в отдельной копии исходников."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

import build
import install


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "исходники шаблона"
        self.workflow = self.source / "workflow"
        for name in build.RELEASE_FILES:
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((build.ROOT / name).read_bytes())
        for name, original in install.template_files().items():
            path = self.workflow / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(original.read_bytes())

    def run_build(self, *args, success=True):
        result = subprocess.run(
            [sys.executable, "-B", self.source / "build.py", *args],
            cwd=self.root,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)

    def test_only_template_files_are_packed(self):
        private_marker = f"private-{self.root.name}"
        for name in (
            ".env",
            ".workflow/runtime/secret.txt",
            "workflow/PROJECT.md",
            "workflow/tasks/0001/TASK.md",
            "workflow/runtime/sessions/master.json",
            "workflow/roles/master.local.md",
            "workflow/dashboard/.DS_Store",
            "workflow/experimental.py",
            "dist/old.zip",
        ):
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(private_marker, encoding="utf-8")

        self.run_build("--version", "0.2.42")
        output = self.source / "dist/workflow_template-0.2.42.zip"
        with ZipFile(output) as archive:
            for name in archive.namelist():
                self.assertTrue(name.startswith("workflow_template/"))
                self.assertNotIn(private_marker.encode(), archive.read(name))
            archive.extractall(self.root)

        template = self.root / "workflow_template"
        packaged = template / ".workflow"
        self.assertTrue((packaged / ".gitignore").is_file())
        self.assertEqual((packaged / "VERSION").read_text().strip(), "0.2.42")
        self.assertEqual((self.workflow / "VERSION").read_text().strip(), install.VERSION)
        self.assertEqual(
            (packaged / "PROJECT.md").read_bytes(), (packaged / "seed/PROJECT.md").read_bytes()
        )
        for name in install.PROGRAM_FILES:
            if name != "VERSION":
                self.assertEqual(
                    (packaged / name).read_bytes(), (self.workflow / name).read_bytes()
                )

        # A ZIP must contain enough source to rebuild itself, even without the original folder.
        subprocess.run([sys.executable, "-B", template / "build.py"], cwd=self.root, check=True)
        self.assertEqual(output.read_bytes(), (template / "dist" / output.name).read_bytes())

    def test_failed_build_preserves_previous_release(self):
        self.run_build()
        output = self.source / "dist" / f"workflow_template-{install.VERSION}.zip"
        previous = output.read_bytes()
        self.run_build("--version", "../invalid", success=False)
        (self.workflow / "config.py").write_text("raise ValueError('test failure')\n")
        self.run_build(success=False)
        (self.workflow / "config.py").unlink()
        self.run_build(success=False)
        self.assertEqual(output.read_bytes(), previous)

    def test_upgrade_to_new_version_preserves_memory(self):
        project = self.root / "project"
        command = [sys.executable, "-B", self.source / "install.py", project]
        subprocess.run(command, check=True)
        memory = project / ".workflow/PROJECT.md"
        memory.write_text("Local notes")
        major, minor, patch = install.version_numbers(install.VERSION)
        newer = f"{major}.{minor}.{patch + 1}"
        (self.workflow / "VERSION").write_text(newer + "\n")
        subprocess.run([*command, "--upgrade"], check=True)
        manifest = json.loads((project / ".workflow/VERSION.json").read_text())
        self.assertEqual(manifest["version"], newer)
        self.assertEqual((project / ".workflow/VERSION").read_text().strip(), newer)
        self.assertEqual(memory.read_text(), "Local notes")


if __name__ == "__main__":
    unittest.main()
