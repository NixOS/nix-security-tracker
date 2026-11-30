import asyncio
import contextlib
import pathlib
import shutil
import signal
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.listeners.nix_evaluation import compressed_log, evaluation_entrypoint
from shared.models.nix_evaluation import NixEvaluation


@pytest.fixture
def waiting_evaluation(make_evaluation: Callable[..., NixEvaluation]) -> NixEvaluation:
    return make_evaluation(state=NixEvaluation.EvaluationState.WAITING)


@contextlib.asynccontextmanager
async def fake_compressed_log(path: pathlib.Path) -> AsyncIterator[int]:
    yield 1


def _run_entrypoint(evaluation: NixEvaluation, returncode: int) -> None:
    """Run evaluation_entrypoint with a mocked subprocess returning the given code."""
    process = MagicMock()
    process.returncode = returncode
    # stdout that immediately yields EOF
    stdout = MagicMock()
    stdout.readline = AsyncMock(return_value=b"")
    process.stdout = stdout
    process.wait = AsyncMock(return_value=returncode)

    mock_repo = MagicMock()
    mock_repo.update_from_ref = AsyncMock()
    mock_git_repo = MagicMock(return_value=mock_repo)

    with (
        patch(
            "shared.listeners.nix_evaluation.perform_evaluation",
            AsyncMock(return_value=process),
        ),
        patch("shared.listeners.nix_evaluation.GitRepo", mock_git_repo),
        patch("shared.listeners.nix_evaluation.compressed_log", fake_compressed_log),
    ):
        asyncio.run(evaluation_entrypoint(0.0, evaluation))


@pytest.mark.django_db(transaction=True)
def test_sigsegv_marks_crashed(
    waiting_evaluation: NixEvaluation,
) -> None:
    _run_entrypoint(waiting_evaluation, -signal.SIGSEGV)
    waiting_evaluation.refresh_from_db()
    assert waiting_evaluation.state == NixEvaluation.EvaluationState.CRASHED


@pytest.mark.django_db(transaction=True)
def test_sigabrt_marks_crashed(
    waiting_evaluation: NixEvaluation,
) -> None:
    _run_entrypoint(waiting_evaluation, -signal.SIGABRT)
    waiting_evaluation.refresh_from_db()
    assert waiting_evaluation.state == NixEvaluation.EvaluationState.CRASHED


@pytest.mark.django_db(transaction=True)
def test_nonzero_exit_marks_failed(
    waiting_evaluation: NixEvaluation,
) -> None:
    _run_entrypoint(waiting_evaluation, 1)
    waiting_evaluation.refresh_from_db()
    assert waiting_evaluation.state == NixEvaluation.EvaluationState.FAILED


@pytest.mark.django_db(transaction=True)
def test_zero_exit_marks_completed(
    waiting_evaluation: NixEvaluation,
) -> None:
    _run_entrypoint(waiting_evaluation, 0)
    waiting_evaluation.refresh_from_db()
    assert waiting_evaluation.state == NixEvaluation.EvaluationState.COMPLETED


@pytest.mark.django_db(transaction=True)
def test_already_completed_evaluation_is_not_re_run(
    make_evaluation: Callable[..., NixEvaluation],
) -> None:
    completed = make_evaluation(state=NixEvaluation.EvaluationState.COMPLETED)
    perform_mock = AsyncMock()

    process = MagicMock()
    stdout = MagicMock()
    stdout.readline = AsyncMock(return_value=b"")
    process.stdout = stdout
    process.wait = AsyncMock(return_value=0)
    perform_mock.return_value = process

    mock_repo = MagicMock()
    mock_repo.update_from_ref = AsyncMock()

    with (
        patch("shared.listeners.nix_evaluation.perform_evaluation", perform_mock),
        patch(
            "shared.listeners.nix_evaluation.GitRepo", MagicMock(return_value=mock_repo)
        ),
        patch("shared.listeners.nix_evaluation.compressed_log", fake_compressed_log),
    ):
        asyncio.run(evaluation_entrypoint(0.0, completed))

    perform_mock.assert_not_called()
    completed.refresh_from_db()
    assert completed.state == NixEvaluation.EvaluationState.COMPLETED


@pytest.mark.skipif(shutil.which("zstd") is None, reason="needs `zstd`")
def test_compressed_log_round_trip(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "evaluation.log.zst"

    async def write() -> None:
        async with compressed_log(path) as fd:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('warning\\n')",
                stderr=fd,
            )
            await process.wait()

    asyncio.run(write())

    result = subprocess.run(
        ["zstd", "-dc", str(path)], capture_output=True, check=True, text=True
    )
    assert result.stdout == "warning\n"
