import pytest
from django.core.exceptions import ValidationError

from shared.models.cve import Cpe, Version, validate_cpe


def test_version_constraint_str_less_equal() -> None:
    v = Version(less_equal="0.4.6")
    assert v.version_constraint_str() == "=<0.4.6"


def test_version_constraint_str_less_than() -> None:
    v = Version(less_than="1.0.0")
    assert v.version_constraint_str() == "<1.0.0"


def test_version_constraint_str_less_than_star() -> None:
    v = Version(less_than="*")
    assert v.version_constraint_str() == "*"


def test_version_constraint_str_exact_version() -> None:
    v = Version(version="1.2.3")
    assert v.version_constraint_str() == "==1.2.3"


def test_version_constraint_str_none() -> None:
    v = Version()
    assert v.version_constraint_str() is None


def test_cpe_accepts_cpe23() -> None:
    validate_cpe("cpe:2.3:a:vendor:product:1.0:*:*:*:*:*:*:*")


def test_cpe_accepts_cpe22() -> None:
    validate_cpe("cpe:/a:vendor:product:1.0")


def test_cpe_rejects_invalid() -> None:
    with pytest.raises(ValidationError):
        Cpe(name="not-a-cpe").clean_fields()


def test_cpe_is_hardware() -> None:
    assert Cpe(name="cpe:2.3:h:acme:device:1.0:*:*:*:*:*:*:*").parsed.is_hardware()
