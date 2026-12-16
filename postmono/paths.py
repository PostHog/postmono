from pathlib import PurePosixPath


def is_plain_name(name: str) -> bool:
    """Whether `name` names one entry of a directory, so joining it to that directory cannot leave it."""
    return name not in ("", ".", "..") and not any(char in name for char in "/\\\0")


def is_repo_path(path: str) -> bool:
    """Whether `path` is spelled the way git spells a repo path: relative, with no empty, `.` or `..` segment.

    Such a path stays inside the repo. Paths are matched as strings, so any other spelling of a path inside the repo
    would match nothing.
    """
    return "\0" not in path and all(part not in ("", ".", "..") for part in path.split("/"))


def is_under(path: str, directory: str) -> bool:
    """Whether `path` is `directory` or a path inside it, compared as strings."""
    return path == directory or path.startswith(f"{directory}/")


def rebase(base: str, glob: str) -> str | None:
    """`glob`, written relative to the directory `base`, as a repo path. None when it leaves the repo."""
    parts: list[str] = []
    for part in PurePosixPath(base, glob).parts:
        if part == "..":
            if not parts:
                return None
            parts.pop()
        elif part != ".":
            parts.append(part)
    return "/".join(parts)
