import pytest

from shared.cache_suggestions import src_position_url

COMMIT = "0e8be3827d0298743ba71b91eea652d43d7dc03d"
URL = f"https://github.com/NixOS/nixpkgs/blob/{COMMIT}/pkgs/by-name/he/hello/package.nix#L47"


@pytest.mark.parametrize(
    "position,url",
    [
        ("/tmp/tmpfh7ff2xs/pkgs/by-name/he/hello/package.nix:47", URL),
        # Relative to Nixpkgs, as in `BranchAttribute`
        ("pkgs/by-name/he/hello/package.nix:47", URL),
        ("/somewhere/else/pkgs/by-name/he/hello/package.nix:47", None),
        ("pkgs/by-name/he/hello/package.nix", None),
        (None, None),
    ],
)
def test_src_position_url(position: str | None, url: str | None) -> None:
    assert src_position_url(COMMIT, position) == url
