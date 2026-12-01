"""The workspace logger keeps its console output off stdout (#433)."""

import logging
import uuid

import pytest

from chipcompiler.utility.log import Logger, create_logger


@pytest.fixture
def logger_name():
    """A logger name of its own: handlers are attached once per name and process."""
    name = f"log-test-{uuid.uuid4().hex}"
    yield name
    logger = logging.getLogger(name)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


def test_console_warnings_go_to_stderr(capsys, logger_name):
    logger = Logger(name=logger_name)

    logger.info("below the console level")
    logger.warning("step finished with a note")

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "WARNING: step finished with a note\n" in captured.err
    assert "below the console level" not in captured.err


def test_log_file_receives_every_level(capsys, tmp_path, logger_name):
    logger = create_logger(name=logger_name, log_dir=tmp_path)

    logger.debug("a note for troubleshooting")
    logger.info("kept in the file")
    logger.warning("on the console as well")

    (log_file,) = tmp_path.iterdir()
    text = log_file.read_text()
    assert " DEBUG a note for troubleshooting\n" in text
    assert " INFO kept in the file\n" in text
    assert " WARNING on the console as well\n" in text
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "WARNING: on the console as well\n")
