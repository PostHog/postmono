import bisect


class TrackedPaths:
    """The files git tracks, as repo paths, and every directory that holds one.

    The caller lists the files, with whatever its checkout needs, such as entries a sparse checkout left out.
    """

    def __init__(self, files: list[str]) -> None:
        self.files = sorted(set(files))
        self.paths: set[str] = set()
        for file in self.files:
            self.paths.add(file)
            parent = file
            while "/" in parent:
                parent = parent.rsplit("/", 1)[0]
                if parent in self.paths:
                    break
                self.paths.add(parent)

    def __contains__(self, path: str) -> bool:
        return path in self.paths

    def is_file(self, path: str) -> bool:
        """Whether git tracks a file at `path`, not only files below it."""
        index = bisect.bisect_left(self.files, path)
        return index < len(self.files) and self.files[index] == path

    def files_under(self, directory: str) -> list[str]:
        """The tracked files below `directory`, in order, without the directories that hold them. `""` is the repo
        root, so every file."""
        if not directory:
            return list(self.files)
        start = bisect.bisect_left(self.files, f"{directory}/")
        # "0" is the character after "/", so every path under the directory sorts before this one.
        end = bisect.bisect_left(self.files, f"{directory}0")
        return self.files[start:end]

    def files_named(self, name: str) -> list[str]:
        """The tracked files with the file name `name`, at any depth."""
        return [path for path in self.files if path == name or path.endswith(f"/{name}")]
