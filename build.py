#!/usr/bin/env python3
"""Собирает ZIP из исходников и проверяет установку во временной папке."""

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import install

ROOT = Path(__file__).resolve().parent
PACKAGE = "workflow_template"

# Перечисляем файлы явно. Отчёты, рабочие проекты и предыдущие ZIP сюда не входят.
PYTHON_TESTS = (
    "build_test.py",
    "usage_test.py",
    "monitoring_test.py",
    "upgrade_test.py",
    "selftest.py",
    "analysis_test.py",
    "settings_test.py",
    "revision_retry_test.py",
    "continue_on_error_test.py",
    "dashboard_test.py",
)
RELEASE_FILES = (
    "README.md",
    "CHANGELOG.md",
    "build.py",
    "install.py",
    "test_support.py",
    "v01-manifest.json",
    "dashboard_logic_test.js",
    "live_test.py",
    *PYTHON_TESTS,
)


def collect_files(version: str) -> dict[str, bytes]:
    """Версия из командной строки меняет только содержимое нового архива."""
    if install.version_numbers(version) < (0, 2, 0):
        raise ValueError("Для этого формата установки нужна версия от 0.2.0")
    if (install.SOURCE / install.MANIFEST).exists():
        raise ValueError("Собирайте релиз из исходников или распакованного ZIP, не из установки")

    sources = {name: ROOT / name for name in RELEASE_FILES}
    for name, path in install.template_files().items():
        sources[f".workflow/{name}"] = path

    files = {}
    for name, path in sorted(sources.items()):
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"Файл отсутствует или является ссылкой — {path}")
        data = path.read_bytes()
        if name == ".workflow/VERSION":
            data = f"{version}\n".encode()
        if name.endswith(".py"):
            compile(data, name, "exec")
        elif name.endswith(".toml"):
            tomllib.loads(data.decode("utf-8"))
        elif name.endswith(".json"):
            json.loads(data)
        files[f"{PACKAGE}/{name}"] = data
    return files


def write_zip(path: Path, files: dict[str, bytes]) -> None:
    with ZipFile(path, "w") as archive:
        for name, data in files.items():
            # Фиксированные дата и права позволяют сравнивать повторные сборки побайтно.
            entry = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, data, compress_type=ZIP_DEFLATED, compresslevel=9)


def verify(path: Path, version: str, run_tests: bool) -> None:
    """Проверяем именно упакованные файлы. Установка и status не вызывают модель."""
    with ZipFile(path) as archive:
        archive.extractall(path.parent)  # Чтение каждого файла также проверяет CRC.
    template = path.parent / PACKAGE
    target = path.parent / "project"

    def run(*command, quiet=False):
        subprocess.run(
            command, cwd=template, check=True, stdout=subprocess.DEVNULL if quiet else None
        )

    run(sys.executable, "-B", "install.py", target, quiet=True)
    workflow = target / ".workflow"
    manifest = json.loads((workflow / install.MANIFEST).read_text(encoding="utf-8"))
    if manifest["version"] != version or set(manifest["programs"]) != set(install.PROGRAM_FILES):
        raise ValueError("Версия или набор установленных файлов не совпадает с релизом")
    run(sys.executable, "-B", workflow / "wf.py", "status", quiet=True)
    if run_tests:
        for test in PYTHON_TESTS:
            run(sys.executable, "-B", test)
        run("node", "dashboard_logic_test.js")


def build(version: str, run_tests: bool = False) -> Path:
    files = collect_files(version)
    output = ROOT / "dist" / f"{PACKAGE}-{version}.zip"
    output.parent.mkdir(exist_ok=True)
    # Не заменяем предыдущую сборку, пока новая не пройдёт все проверки.
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        candidate = Path(temp) / output.name
        write_zip(candidate, files)
        verify(candidate, version, run_tests)
        candidate.replace(output)
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", default=install.VERSION, help="номер релиза, например 0.2.2")
    parser.add_argument(
        "--test", action="store_true", help="полный набор локальных тестов с Node.js"
    )
    args = parser.parse_args()
    try:
        output = build(args.version, args.test)
    except (OSError, ValueError, SyntaxError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Ошибка сборки — {error}\n")
    print(f"Готово — {output}")
    print(f"SHA-256  {hashlib.sha256(output.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    main()
