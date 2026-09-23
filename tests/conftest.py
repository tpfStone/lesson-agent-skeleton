import pytest

from lesson_agent.contracts import TaskInput
from lesson_agent.service import LessonService


@pytest.fixture
def task():
    return TaskInput(subject="科学", grade="五年级", topic="用材料证据解释蒸发现象")


@pytest.fixture
def service(tmp_path):
    return LessonService(tmp_path / "state.sqlite3", tmp_path / "artifacts")


@pytest.fixture
async def completed(service, task):
    summary = await service.generate(task)
    assert summary["run_status"] == "completed", summary
    return service, summary
