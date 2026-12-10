"""Every background-worker workflow loads in the Temporal sandbox."""

import subprocess
import sys
import textwrap


def test_background_workflows_load_in_sandbox() -> None:
    # Isolate the process-wide hook so this regression does not depend on or
    # change the order in which the rest of the unit suite imports FastMCP.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""\
                import asyncio
                import fastmcp
                from temporalio import workflow
                from tracecat.background import worker
                from tracecat.background.sandbox import new_sandbox_runner

                assert worker.BACKGROUND_WORKFLOWS, "no background workflows registered"

                async def validate():
                    for cls in worker.BACKGROUND_WORKFLOWS:
                        definition = workflow._Definition.must_from_class(cls)
                        new_sandbox_runner().prepare_workflow(definition)

                asyncio.run(validate())
                """),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
