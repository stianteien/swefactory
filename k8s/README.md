# Kubernetes deploy (namespace `swefactory`)

Images come from GitHub Container Registry (`ghcr.io/stianteien/swefactory-{api,web,worker}`).
Owner is set to `stianteien`.

```sh
kubectl apply -f k8s/namespace.yaml
cp k8s/secrets.example.yaml k8s/secrets.yaml   # fill in (Postgres, LiteLLM, S3 keys, Cloudflare tunnel token), never commit
kubectl apply -f k8s/secrets.yaml
kubectl apply -k k8s/
kubectl -n swefactory port-forward svc/web 8080:80
```

Everything else is in this folder, including the ConfigMaps. Two of them are generated copies of files that
docker compose uses too, so there is one source of truth:

| ConfigMap | Source | Mounted by |
|---|---|---|
| `workflows-configmap.yaml` | `workflows/*.yaml` | api |
| `searxng-configmap.yaml` | `searxng/settings.yml` | searxng |

After editing a source file, run `scripts/gen-k8s-configmaps.sh`, commit the result, apply it again, and restart
the pods that mount it (ConfigMap changes aren't picked up by running pods):
`kubectl -n swefactory rollout restart deploy/api deploy/searxng`.

Agents get web search through `searxng.yaml` (stages with `search: true`). Behind a TLS-inspecting proxy its
searches fail with certificate errors; compose mounts `./certs` for that, k8s has no equivalent mount.

Ticket files live in RustFS (`rustfs.yaml`, 20Gi volume, S3 keys from the `swefactory-env` secret).

Corporate CA certs (`certs/*.crt`) are baked into the images at build time, so build them with
those certs present.

Workers run as one pod per stage run (`RUNNER=k8s`), created by the API with the RBAC in `api.yaml`.
They pull `swefactory-worker` using the `ghcr-pull` secret.

## CI

`.github/workflows/images.yml` builds all three images on every PR (no push) and pushes them to
ghcr on `main` (`latest` + `sha-<short>`) and on `v*` tags. The repo's `certs/*.crt` are git-ignored,
so CI images are built without the corporate CA; that's fine for GitHub-hosted runners.

## Cloudflare Tunnel

`cloudflared.yaml` runs the tunnel connector (2 replicas) using `CLOUDFLARE_TUNNEL_TOKEN` from `swefactory-env`.
Add public hostnames in the Cloudflare dashboard pointing at in-cluster services, e.g. `http://web.swefactory.svc.cluster.local:80`.
