"""Run the Compose env scripts against throwaway copies of the env files."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PREVIOUS_SHIPPED_MINIO_PASSWORD = "password"
ENV_SH_ANSWERS = "y\nlocalhost\nn\nadmin@example.com\n"
MIGRATION_ANSWERS = "n\ny\n"
OTHER_GENERATED_SECRETS = (
    "TRACECAT__DB_ENCRYPTION_KEY",
    "TRACECAT__SERVICE_KEY",
    "TRACECAT__SIGNING_SECRET",
    "USER_AUTH_SECRET",
    "TRACECAT__TUNNEL_SERVER_KEY",
)


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", maxsplit=1)
        values[key] = value
    return values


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
    assert read_env(REPO_ROOT / ".env.example")["MINIO_ROOT_PASSWORD"] == ""


def test_env_sh_generates_a_unique_minio_root_password(install_dir: Path) -> None:
    run_script(install_dir, "env.sh", ENV_SH_ANSWERS)
    first = read_env(install_dir / ".env")["MINIO_ROOT_PASSWORD"]
    run_script(install_dir, "env.sh", "y\n" + ENV_SH_ANSWERS)
    second = read_env(install_dir / ".env")["MINIO_ROOT_PASSWORD"]

    assert re.fullmatch(r"[0-9a-f]{64}", first)
    assert first != second


@pytest.mark.parametrize("old_value", [PREVIOUS_SHIPPED_MINIO_PASSWORD, ""])
def test_env_migration_replaces_a_missing_or_shipped_minio_root_password(
    install_dir: Path, old_value: str
) -> None:
    run_script(install_dir, "env.sh", ENV_SH_ANSWERS)
    env_file = install_dir / ".env"
    env_file.write_text(
        re.sub(
            r"^MINIO_ROOT_PASSWORD=.*$",
            f"MINIO_ROOT_PASSWORD={old_value}",
            env_file.read_text(),
            flags=re.MULTILINE,
        )
    )
    before = read_env(env_file)

    run_script(install_dir, "env-migration.sh", MIGRATION_ANSWERS)
    after = read_env(env_file)

    assert re.fullmatch(r"[0-9a-f]{64}", after["MINIO_ROOT_PASSWORD"])
    for key in OTHER_GENERATED_SECRETS:
        assert after[key] == before[key], key


def test_env_migration_keeps_a_custom_minio_root_password(install_dir: Path) -> None:
    run_script(install_dir, "env.sh", ENV_SH_ANSWERS)
    env_file = install_dir / ".env"
    before = read_env(env_file)

    run_script(install_dir, "env-migration.sh", MIGRATION_ANSWERS)
    after = read_env(env_file)

    for key in ("MINIO_ROOT_PASSWORD", *OTHER_GENERATED_SECRETS):
        assert after[key] == before[key], key
