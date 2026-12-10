"""Collect reports from the existing offline app-test containers and map their files to the catalog."""

import hashlib
import xml.etree.ElementTree as ET
from pathlib import Path

# Python uses the app's built image and dependencies. Standard output is reserved for the report.
PYTHON_TOO_OLD = "Python coverage requires Python 3.11 or later"
PYTHON_RUN = f"""
import contextlib
import os
import sys
import unittest

argv = ["unittest", *sys.argv[1:]]
if sys.version_info < (3, 11):
    print({PYTHON_TOO_OLD!r})
    with contextlib.redirect_stdout(sys.stderr):
        unittest.main(module=None, argv=argv)

sys.path.insert(0, "/coverage-tool")
from coverage import Coverage

coverage = Coverage(config_file=False, data_file="/tmp/.coverage", branch=True, source=[os.getcwd()], omit=["*/tests/*"])
with contextlib.redirect_stdout(sys.stderr):
    coverage.start()
    run = unittest.main(module=None, argv=argv, exit=False)
    coverage.stop()
if not run.result.wasSuccessful():
    sys.exit(1)
if run.result.testsRun:
    coverage.xml_report(outfile="-")
"""

NODE_FLAGS = [
    "--experimental-test-coverage",
    "--test-coverage-exclude=tests/**",
    "--test-reporter=dot",
    "--test-reporter-destination=stderr",
    "--test-reporter=lcov",
    "--test-reporter-destination=stdout",
]


class Reports:
    """Write one Cobertura file per Python app and a single LCOV report for the catalog."""

    def __init__(self, catalog: Path, output: Path, tool: Path):
        self.catalog = catalog.resolve()
        self.tool = tool.resolve()
        self.output = output
        if not (self.tool / "coverage" / "__init__.py").is_file():
            raise ValueError("The coverage tool folder must contain the coverage.py package")
        self.output.mkdir(parents=True)

    def source(self, app: str, filename: str) -> str:
        """Each record must name a real file within its app's source directory."""
        root = Path(app).resolve()
        path = (root / filename).resolve()
        if not path.is_file() or root not in path.parents:
            raise ValueError(f"Coverage source {filename!r} is missing from the app")
        return path.relative_to(self.catalog).as_posix()

    def python(self, app: str, report: str) -> None:
        try:
            tree = ET.fromstring(report)
        except ET.ParseError as error:
            raise ValueError("Expected a Python Cobertura report") from error
        sources = tree.find("sources")
        if tree.tag != "coverage" or sources is None:
            raise ValueError("Expected a Python Cobertura report")
        sources.clear()
        ET.SubElement(sources, "source").text = "."
        for entry in tree.findall(".//class"):
            entry.set("filename", self.source(app, entry.get("filename", "")))
        relative = Path(app).resolve().relative_to(self.catalog).as_posix()
        suffix = hashlib.sha256(relative.encode()).hexdigest()[:16]
        ET.ElementTree(tree).write(self.output / f"python-{suffix}.xml", encoding="utf-8", xml_declaration=True)

    def javascript(self, app: str, report: str) -> None:
        lines = report.splitlines()
        if not any(line == "end_of_record" for line in lines):
            raise ValueError("Expected a JavaScript LCOV report")
        resolved = [
            "SF:" + self.source(app, line[3:]) if line.startswith("SF:") else line
            for line in lines
        ]
        with (self.output / "catalog.lcov").open("a", encoding="utf-8") as output:
            output.writelines(line + "\n" for line in resolved)
