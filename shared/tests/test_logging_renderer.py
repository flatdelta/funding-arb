from __future__ import annotations

import io
import json

import pytest
import structlog

from shared.logging import configure_stdout_logging


class _Tty(io.StringIO):
    """A stdout that claims to be a terminal."""

    def isatty(self) -> bool:
        return True


class _Pipe(io.StringIO):
    def isatty(self) -> bool:
        return False


@pytest.fixture(autouse=True)
def _no_inherited_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOG_FORMAT", raising=False)


def _emit(monkeypatch: pytest.MonkeyPatch, stream: io.StringIO) -> str:
    monkeypatch.setattr("sys.stdout", stream)
    configure_stdout_logging(service="test")
    structlog.get_logger().info("book_read_retry", exchange="bybit", kept=241)
    return stream.getvalue()


class TestRendererChoice:
    def test_a_pipe_gets_json_because_a_collector_is_reading(self, monkeypatch: pytest.MonkeyPatch) -> None:
        line = _emit(monkeypatch, _Pipe())

        parsed = json.loads(line)
        assert parsed["event"] == "book_read_retry"
        assert parsed["exchange"] == "bybit"
        assert parsed["kept"] == 241
        assert parsed["service"] == "test"

    def test_a_terminal_gets_colour_because_a_person_is_reading(self, monkeypatch: pytest.MonkeyPatch) -> None:
        line = _emit(monkeypatch, _Tty())

        with pytest.raises(json.JSONDecodeError):
            json.loads(line)
        assert "book_read_retry" in line

    def test_the_env_var_still_overrides_both_ways(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Detection can be wrong - a container with a TTY attached, a human tailing a pipe."""
        monkeypatch.setenv("LOG_FORMAT", "json")
        assert json.loads(_emit(monkeypatch, _Tty()))["event"] == "book_read_retry"

        monkeypatch.setenv("LOG_FORMAT", "console")
        with pytest.raises(json.JSONDecodeError):
            json.loads(_emit(monkeypatch, _Pipe()))


class TestFieldsSurviveTheRender:
    def test_every_bound_field_reaches_the_json(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The point of the change: `_msg:="x" | stats by (venue)` needs the fields, not a sentence
        that happens to contain them.
        """
        stream = _Pipe()
        monkeypatch.setattr("sys.stdout", stream)
        configure_stdout_logging(service="data-daemon")
        structlog.get_logger().bind(exchange="gate").warning("books_missing", markets=82, of=897)

        parsed = json.loads(stream.getvalue())

        assert (parsed["exchange"], parsed["markets"], parsed["of"]) == ("gate", 82, 897)
        assert parsed["level"] == "warning"
        assert "timestamp" in parsed
