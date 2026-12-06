"""Starts worker containers (Docker) or worker pods (Kubernetes, RUNNER=k8s)."""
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


class K8sRunner:
    """One bare pod per stage run; the pod name is stored in StageRun.container_id."""

    def __init__(self):
        from kubernetes import client, config

        config.load_incluster_config()
        self.k = client
        self.api = client.CoreV1Api()
        self.image = os.environ["WORKER_IMAGE"]
        self.ns = os.environ.get("WORKER_NAMESPACE") or open(
            "/var/run/secrets/kubernetes.io/serviceaccount/namespace"
        ).read().strip()

    def start(self, run_id: int, token: str, timeout: int, extra_env: dict | None = None) -> str:
        k = self.k
        env = {
            "API_URL": os.environ["WORKER_API_URL"],
            "RUN_ID": str(run_id),
            "RUN_TOKEN": token,
            "ANTHROPIC_BASE_URL": os.environ["LITELLM_BASE_URL"],
            "ANTHROPIC_AUTH_TOKEN": os.environ["LITELLM_AUTH_TOKEN"],
            "ANTHROPIC_MODEL": os.environ["MODEL_DEFAULT"],
            "ANTHROPIC_SMALL_FAST_MODEL": os.environ.get("MODEL_FAST") or os.environ["MODEL_DEFAULT"],
            **(extra_env or {}),
        }
        name = f"swefactory-run-{run_id}"
        pull = os.environ.get("WORKER_PULL_SECRET")
        pod = k.V1Pod(
            metadata=k.V1ObjectMeta(name=name, labels={"swefactory.run": str(run_id)}),
            spec=k.V1PodSpec(
                restart_policy="Never",
                automount_service_account_token=False,
                image_pull_secrets=[k.V1LocalObjectReference(name=pull)] if pull else None,
                containers=[
                    k.V1Container(
                        name="worker",
                        image=self.image,
                        image_pull_policy="Always",
                        env=[k.V1EnvVar(name=n, value=v) for n, v in env.items()],
                        # No requests or limits: agents mostly wait on the LLM, and limits alone make Kubernetes
                        # reserve the full limit per pod, so a few runs fill the cluster.
                    )
                ],
            ),
        )
        try:
            self.api.create_namespaced_pod(self.ns, pod)
        except k.ApiException as e:
            if e.status != 409:
                raise
            self.remove(name, force=True)  # leftover from a previous attempt with the same run id
            self.api.create_namespaced_pod(self.ns, pod)
        return name

    def status(self, cid: str) -> str:
        from kubernetes.client import ApiException

        try:
            pod = self.api.read_namespaced_pod(cid, self.ns)
        except ApiException as e:
            if e.status == 404:
                return "missing"
            raise
        return "running" if pod.status.phase in ("Pending", "Running") else "exited"

    def logs(self, cid: str, tail: int = 30) -> str:
        from kubernetes.client import ApiException

        try:
            return self.api.read_namespaced_pod_log(cid, self.ns, tail_lines=tail)
        except ApiException:
            return ""

    def remove(self, cid: str, force: bool = False):
        from kubernetes.client import ApiException

        try:
            self.api.delete_namespaced_pod(cid, self.ns, grace_period_seconds=0 if force else None)
        except ApiException as e:
            if e.status != 404:
                raise


def make_runner():
    return K8sRunner() if os.environ.get("RUNNER") == "k8s" else DockerRunner()
