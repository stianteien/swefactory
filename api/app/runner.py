"""Starts worker containers. Swap this class for a K8s Job runner later."""
import os

import docker


class DockerRunner:
    def __init__(self):
        self.client = docker.from_env()
        self.image = os.environ["WORKER_IMAGE"]

    def start(self, run_id: int, token: str, timeout: int, extra_env: dict | None = None) -> str:
        env = {
            "API_URL": os.environ["WORKER_API_URL"],
            "RUN_ID": str(run_id),
            "RUN_TOKEN": token,
            "ANTHROPIC_BASE_URL": os.environ["LITELLM_BASE_URL"],
            "ANTHROPIC_AUTH_TOKEN": os.environ["LITELLM_AUTH_TOKEN"],
            "ANTHROPIC_MODEL": os.environ["MODEL_DEFAULT"],
            "ANTHROPIC_SMALL_FAST_MODEL": os.environ.get("MODEL_FAST") or os.environ["MODEL_DEFAULT"],
            **(extra_env or {}),  # TARGET_REPO / GITHUB_TOKEN of the ticket's project
        }
        c = self.client.containers.run(
            self.image,
            detach=True,
            environment=env,
            network=os.environ.get("WORKER_NETWORK"),
            mem_limit="2g",
            nano_cpus=2_000_000_000,
            labels={"swefactory.run": str(run_id)},
            name=f"swefactory-run-{run_id}",
        )
        return c.id

    def status(self, cid: str) -> str:
        try:
            c = self.client.containers.get(cid)
        except docker.errors.NotFound:
            return "missing"
        c.reload()
        return "running" if c.status in ("created", "running") else "exited"

    def logs(self, cid: str, tail: int = 30) -> str:
        try:
            return self.client.containers.get(cid).logs(tail=tail).decode(errors="replace")
        except docker.errors.NotFound:
            return ""

    def remove(self, cid: str, force: bool = False):
        try:
            self.client.containers.get(cid).remove(force=force)
        except docker.errors.NotFound:
            pass
