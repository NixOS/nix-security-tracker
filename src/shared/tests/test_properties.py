import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from shared.cache_suggestions import is_version_affected
from shared.models.cve import Version, parse_version
from shared.tests.strategies import (
    numeric_versions,
    prerelease_markers,
    statuses,
    upper_bound_constraints,
    version_parts,
)


@given(st.lists(statuses))
def test_version_status_is_one_of_the_inputs(values: list[str]) -> None:
    result = is_version_affected(values)
    if values:
        assert result in values
    else:
        assert result == Version.Status.UNKNOWN


@given(st.lists(statuses))
def test_affected_takes_priority(values: list[str]) -> None:
    result = is_version_affected(values)
    if Version.Status.AFFECTED in values:
        assert result == Version.Status.AFFECTED
    elif Version.Status.UNKNOWN in values:
        assert result == Version.Status.UNKNOWN


@given(st.text())
def test_parse_version_never_raises(version: str) -> None:
    parse_version(version)


@given(version_parts, version_parts)
def test_numeric_versions_compare_part_by_part(a: list[int], b: list[int]) -> None:
    parsed_a = parse_version(".".join(map(str, a)))
    parsed_b = parse_version(".".join(map(str, b)))
    assert parsed_a is not None and parsed_b is not None
    assert (parsed_a < parsed_b) == (a < b)
    assert (parsed_a == parsed_b) == (a == b)


@given(
    numeric_versions,
    st.sampled_from(["", "-", ".", "_"]),
    prerelease_markers,
    st.integers(min_value=0, max_value=99),
)
def test_prerelease_sorts_before_release(
    release: str, separator: str, marker: str, number: int
) -> None:
    prerelease = parse_version(f"{release}{separator}{marker}{number}")
    parsed_release = parse_version(release)
    assert prerelease is not None and parsed_release is not None
    assert prerelease < parsed_release


@given(upper_bound_constraints(), numeric_versions)
def test_upper_bound_decides_the_status(constraint: Version, version: str) -> None:
    parsed = parse_version(version)
    bound = parse_version(constraint.less_than or constraint.less_equal)
    assert parsed is not None and bound is not None
    inside = parsed < bound if constraint.less_than else parsed <= bound
    expected = Version.Status(constraint.status) if inside else Version.Status.UNKNOWN
    assert constraint.affects(version) == expected


@pytest.mark.xfail(reason="lower bounds are ignored, see #1627", strict=True)
@given(numeric_versions, numeric_versions, numeric_versions)
def test_version_below_the_range_is_not_affected(
    start: str, end: str, version: str
) -> None:
    parsed_start = parse_version(start)
    parsed_end = parse_version(end)
    parsed = parse_version(version)
    assert parsed_start is not None and parsed_end is not None and parsed is not None
    assume(parsed < parsed_start < parsed_end)
    constraint = Version(status=Version.Status.AFFECTED, version=start, less_than=end)
    assert constraint.affects(version) == Version.Status.UNKNOWN
