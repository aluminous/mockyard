"""GHES subdomain isolation: the names under the enterprise hostname and what each answers.

With subdomain isolation a GHES instance serves user content and some services on subdomains
of its hostname instead of paths ("Enabling subdomain isolation" in the GHES admin docs lists
them). The emulator answers every one of those names whatever ``enterprise.subdomain_isolation``
says, so a request to one never leaves the environment: the ones it has an equivalent for are
served, the others get a 501 that names the host. The setting only decides which URL form the
emulator writes into its responses (docs/ghes.md, "Subdomain isolation").

``gist-assets``, ``gist-raw`` and ``render`` are names of older releases (the 2.9 to 3.6 tables),
kept so an application configured for one of those does not reach a real host either.

``api`` is not in GitHub's list. It is here because applications configured the github.com way
(``https://api.<host>``) call it: the REST API without the ``/api/v3`` prefix.
"""

from __future__ import annotations

SERVED: dict[str, str] = {
    "api": "the REST API without the /api/v3 prefix",
    "raw": "raw file content at /<owner>/<repo>/<ref>/<path>",
}
"""Subdomain label -> what the emulator serves there."""

REFUSED: dict[str, str] = {
    "assets": "static assets of the web interface",
    "avatars": "avatar images",
    "codeload": "source archives (zipball, tarball)",
    "containers": "the Container registry",
    "docker": "the Docker registry of GitHub Packages",
    "gist": "gists",
    "gist-assets": "gist assets (GHES before 2.15)",
    "gist-raw": "raw gist files (GHES before 2.15)",
    "maven": "the Maven registry of GitHub Packages",
    "media": "Git LFS and media objects",
    "notebooks": "rendered notebooks",
    "npm": "the npm registry of GitHub Packages",
    "nuget": "the NuGet registry of GitHub Packages",
    "pages": "GitHub Pages sites",
    "render": "rendered files (GHES before 3.7; later notebooks and viewscreen)",
    "reply": "reply-by-email",
    "rubygems": "the RubyGems registry of GitHub Packages",
    "uploads": "uploads (release assets)",
    "viewscreen": "rendered files",
}
"""Subdomain label -> what a real instance serves there; the emulator answers 501."""

LABELS: tuple[str, ...] = (*SERVED, *sorted(REFUSED))


def subdomain_hostnames(hostname: str) -> list[str]:
    """Every isolation name under ``hostname`` (``api.<hostname>``, ``raw.<hostname>``, ...):
    what must resolve inside the environment besides the hostname itself."""
    host = hostname.lower().rstrip(".")
    return [f"{label}.{host}" for label in LABELS]


def split_host(host: str, main_hosts: frozenset[str] | set[str] = frozenset()) -> tuple[
        str | None, str]:
    """``(label, base)`` for a ``Host`` value (port kept in ``base``): ``api.ghes.test:8443``
    -> ``("api", "ghes.test:8443")``. ``(None, host)`` when the first label is not an isolation
    subdomain, or the name (without port) is one of ``main_hosts`` (an enterprise hostname may
    itself start with one of the labels)."""
    name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
    if name.lower().rstrip(".") in main_hosts:
        return None, host
    label, dot, base = host.partition(".")
    if dot and base and label.lower() in SERVED | REFUSED and not base.startswith((".", ":")):
        return label.lower(), base
    return None, host
