"""A logged exception must not carry variable values such as API tokens."""

from loguru import logger

from drive_audit.logger_config import configure_logger


def _fail(headers):
    raise ValueError("planfix is down")


def test_logged_exception_has_no_variable_values(tmp_path, capsys):
    log_file = tmp_path / "app.log"
    configure_logger(log_file_path=log_file)
    headers = {"Authorization": "Bearer " + "secret" + "-value"}
    try:
        _fail(headers)
    except ValueError as exc:
        logger.exception("Failed: {}", exc)
    finally:
        logger.remove()

    for output in (log_file.read_text(encoding="utf-8"), capsys.readouterr().err):
        assert "planfix is down" in output
        assert "secret-value" not in output
