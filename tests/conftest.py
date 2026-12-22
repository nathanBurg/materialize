"""Keep pytest off the developer store, S3, and printer."""

from pathlib import Path

import pytest

from materialize import config, trajectory

CHECKOUT_CONFIG = Path(__file__).resolve().parents[1] / "materialize.toml"

# A test that copies os.environ used to publish a run into data/store, and
# would upload to S3 when those variables were set. Drop them for every test.
ISOLATED_ENV = (
    "MATERIALIZE_STORAGE",
    "MATERIALIZE_STORAGE_ROOT",
    "MATERIALIZE_PARTS_PREFIX",
    "MATERIALIZE_RUNS_PREFIX",
    "MATERIALIZE_SNAPSHOTS_PREFIX",
    "MATERIALIZE_HISTORY_PREFIX",
    "MATERIALIZE_LOGS_PREFIX",
    "MATERIALIZE_MULTIPART_THRESHOLD",
    "MATERIALIZE_BACKUP_ACCOUNT_ID",
    "MATERIALIZE_BACKUP_ENDPOINT_URL",
    "MATERIALIZE_BACKUP_ACCESS_KEY_ID",
    "MATERIALIZE_BACKUP_SECRET_ACCESS_KEY",
    "MATERIALIZE_VIEW_HOST",
    "MATERIALIZE_VIEW_PORT",
    "MATERIALIZE_VIEW_TOKEN",
    "MATERIALIZE_RUNS",
    "MATERIALIZE_PRINTER",
    "MATERIALIZE_PROCESS",
    "MATERIALIZE_FILAMENT",
    "MATERIALIZE_ORCA_MACHINE",
    "MATERIALIZE_ORCA_PROCESS",
    "MATERIALIZE_ORCA_FILAMENT",
    "ORCA_SLICER",
    "ORCA_ROOT",
    "MATERIALIZE_SKIP_ORCA_PREFLIGHT",
    "S3_BUCKET",
    "S3_ACCESS_KEY_ID",
    "S3_SECRET_ACCESS_KEY",
    "S3_REGION",
    "S3_ENDPOINT_URL",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_DEFAULT_REGION",
    "AWS_PROFILE",
    "AWS_SHARED_CREDENTIALS_FILE",
    "PRINTER_HOST",
    "PRINTER_SERIAL",
    "PRINTER_ACCESS_CODE",
    "PRINTER_MODEL",
    "PRINTER_MQTT_PORT",
    "PRINTER_FTP_PORT",
    "PRINTER_CAMERA_PORT",
    "PRINTER_CA_FILE",
    "MATERIALIZE_TRAJECTORY_DIR",
    "MATERIALIZE_TRAJECTORY_BUCKET",
    "MATERIALIZE_SESSION_ID",
    "MATERIALIZE_PROMPT_ID",
    "MATERIALIZE_AGENT_PROMPT",
    "MATERIALIZE_AGENT_NAME",
    "MATERIALIZE_AGENT",
    "MATERIALIZE_AGENT_MODEL",
    "MATERIALIZE_MODEL",
    "MATERIALIZE_PROJECT",
    "MATERIALIZE_REPO",
    "R2_BUCKET",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_ENDPOINT_URL",
    "R2_ACCOUNT_ID",
    "R2_REGION",
)


def _ignore_checkout_config(find):
    def lookup(start):
        path = find(start)
        return None if path == CHECKOUT_CONFIG else path

    return lookup


@pytest.fixture(autouse=True)
def _isolate_storage_and_printer(monkeypatch):
    # Keep discovery working in test projects without using the developer's
    # artifact store, history store or trajectory bucket.
    monkeypatch.setattr(config, "find_config", _ignore_checkout_config(config.find_config))
    monkeypatch.setattr(trajectory, "_project_file", _ignore_checkout_config(trajectory._project_file))
    for name in ISOLATED_ENV:
        monkeypatch.delenv(name, raising=False)
    # Trajectory logging is on by default. Keep the suite from writing
    # ~/.materialize on every CLI call. Trajectory tests opt back in.
    monkeypatch.setenv("MATERIALIZE_TRAJECTORY_LOG", "0")
