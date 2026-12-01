"""Windows path support for an installed product's private Python environment."""

from functools import wraps
from importlib import machinery, resources
from pathlib import Path
import sys


_original = resources.files
_loaders = (
    (machinery.ExtensionFileLoader, machinery.EXTENSION_SUFFIXES),
    (machinery.SourceFileLoader, machinery.SOURCE_SUFFIXES),
    (machinery.SourcelessFileLoader, machinery.BYTECODE_SUFFIXES),
)


class ProductFileFinder(machinery.FileFinder):
    def __init__(self, directory, extended):
        super().__init__(directory, *_loaders)
        self._extended = machinery.FileFinder(str(extended), *_loaders)

    def find_spec(self, fullname, target=None):
        normal = super().find_spec(fullname, target)
        if normal is not None and normal.loader is not None:
            return normal
        extended = self._extended.find_spec(fullname, target)
        # A normal lookup may see a package directory but miss its long
        # __init__.py and mistakenly describe it as a namespace package.
        if extended is not None and (normal is None or extended.loader is not None):
            # Late imports must leave the verified private payload intact.
            sys.dont_write_bytecode = True
            return extended
        return normal

    def invalidate_caches(self):
        super().invalidate_caches()
        self._extended.invalidate_caches()


def install(site, extended):
    site, extended = Path(site), Path(extended)

    def find_in_product(path):
        directory = Path(path)
        if directory.is_relative_to(site):
            private_path = extended / directory.relative_to(site)
            if private_path.is_dir():
                return ProductFileFinder(path, private_path)
        raise ImportError(path=path)

    sys.path_hooks.insert(0, find_in_product)
    for path in list(sys.path_importer_cache):
        if Path(path).is_relative_to(site):
            del sys.path_importer_cache[path]

    # Python 3.12 caller inference skips frames named wrapper.
    @wraps(_original)
    def wrapper(*args, **kwargs):
        path = _original(*args, **kwargs)
        if isinstance(path, Path) and path.is_relative_to(site):
            return extended / path.relative_to(site)
        return path

    resources.files = wrapper
