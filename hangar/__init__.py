"""Hangar: self-hosted code hosting with a CLI and web GUI, plus GitHub support."""

__version__ = "0.2.0"


def forge_for(repo, local=None):
    """`owner/name` is a GitHub repository; a bare `name` is hosted here."""
    if isinstance(repo, str) and "/" in repo:
        from .github import GitHubForge
        return GitHubForge()
    if local is None:
        from .local import LocalForge
        local = LocalForge()
    return local
