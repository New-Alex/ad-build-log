"""Keep the demo fixtures, exclude the development suites from wheels."""
from setuptools import setup
from setuptools.command.build_py import build_py


class BuildPackage(build_py):
    def find_package_modules(self, package, package_dir):
        return [row for row in super().find_package_modules(package, package_dir)
                if not row[1].startswith("test_")]


setup(cmdclass={"build_py": BuildPackage})
