"""
Hypothesis strategies for property tests.

Import these instead of writing generators inline, and add new ones here when they could be reused.
"""

from hypothesis import strategies as st

from shared.models.cve import Version

statuses = st.sampled_from(Version.Status)

# Dotted numeric versions such as `1.2.3`, which is what most packages use.
version_parts = st.lists(
    st.integers(min_value=0, max_value=999), min_size=1, max_size=4
)
numeric_versions = version_parts.map(lambda parts: ".".join(map(str, parts)))

# Markers that `parse_version` treats as pre-releases.
prerelease_markers = st.sampled_from(["pre", "rc", "alpha", "beta", "dev"])


@st.composite
def upper_bound_constraints(draw: st.DrawFn) -> Version:
    """An unsaved `Version` with only an upper bound, as in `lessThan` or `lessThanOrEqual`."""
    bound = draw(numeric_versions)
    status = draw(statuses)
    if draw(st.booleans()):
        return Version(status=status, less_than=bound)
    return Version(status=status, less_equal=bound)
