"""Run the Compose env scripts against throwaway copies of the env files."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from dotenv import dotenv_values

REPO_ROOT = Path(__file__).resolve().parents[2]
ENV_SH_ANSWERS = "y\nlocalhost\nn\nadmin@example.com\n"
MIGRATION_ANSWERS = "n\ny\n"
GENERATED_PASSWORD = re.compile(r"[0-9a-f]{64}")
OTHER_GENERATED_SECRETS = (
    "TRACECAT__DB_ENCRYPTION_KEY",
    "TRACECAT__SERVICE_KEY",
    "TRACECAT__SIGNING_SECRET",
    "USER_AUTH_SECRET",
    "TRACECAT__TUNNEL_SERVER_KEY",
)


def run_script(cwd: Path, script: str, answers: str) -> None:
    subprocess.run(
        ["bash", str(REPO_ROOT / script)],
        cwd=cwd,
        input=answers,
        capture_output=True,
        text=True,
        check=True,
    )


@pytest.fixture
def install_dir(tmp_path: Path) -> Path:
    shutil.copy(REPO_ROOT / ".env.example", tmp_path / ".env.example")
    return tmp_path


def test_env_example_ships_no_minio_root_password() -> None:
    assert dotenv_values(REPO_ROOT / ".env.example")["MINIO_ROOT_PASSWORD"] == ""


def test_env_sh_generates_a_unique_minio_root_password(install_dir: Path) -> None:
    run_script(install_dir, "env.sh", ENV_SH_ANSWERS)
    first = dotenv_values(install_dir / ".env")["MINIO_ROOT_PASSWORD"]
    run_script(install_dir, "env.sh", "y\n" + ENV_SH_ANSWERS)
    second = dotenv_values(install_dir / ".env")["MINIO_ROOT_PASSWORD"]

    assert first and GENERATED_PASSWORD.fullmatch(first)
    assert first != second


@pytest.mark.parametrize(
    ("old_line", "kept"),
    [
        ("MINIO_ROOT_PASSWORD=password", True),
        ("MINIO_ROOT_PASSWORD=custom-password", True),
        ("MINIO_ROOT_PASSWORD=", False),
        (None, False),
    ],
    ids=["previous-default", "custom", "empty", "missing"],
)
def test_env_migration_keeps_an_existing_minio_root_password(
    install_dir: Path, old_line: str | None, kept: bool
) -> None:
    run_script(install_dir, "env.sh", ENV_SH_ANSWERS)
    env_file = install_dir / ".env"
    lines = [
        line
        for line in env_file.read_text().splitlines()
        if not line.startswith("MINIO_ROOT_PASSWORD=")
    ]
    if old_line is not None:
        lines.append(old_line)
    env_file.write_text("\n".join(lines) + "\n")
    before = dotenv_values(env_file)

    run_script(install_dir, "env-migration.sh", MIGRATION_ANSWERS)
    after = dotenv_values(env_file)

    password = after["MINIO_ROOT_PASSWORD"]
    if kept:
        assert password == before["MINIO_ROOT_PASSWORD"]
    else:
        assert password and GENERATED_PASSWORD.fullmatch(password)
    for key in OTHER_GENERATED_SECRETS:
        assert after[key] == before[key], key
