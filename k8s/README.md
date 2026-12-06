# Kubernetes deploy (namespace `swefactory`)

Images come from GitHub Container Registry (`ghcr.io/stianteien/swefactory-{api,web,worker}`).
Owner is set to `stianteien`.

```sh
kubectl apply -f k8s/namespace.yaml
cp k8s/secrets.example.yaml k8s/secrets.yaml   # fill in (Postgres, LiteLLM, S3 keys), never commit
kubectl apply -f k8s/secrets.yaml
kubectl kustomize --load-restrictor=LoadRestrictionsNone k8s/ | kubectl apply -f -
kubectl -n swefactory port-forward svc/web 8080:80
```

Everything else is in this folder. The flag is needed because the workflow definitions are read from the
repo's `workflows/` directory (shared with docker compose); `kubectl apply -k` alone would refuse to load them.
Add a new workflow file to `configMapGenerator` in `kustomization.yaml`. Editing a workflow changes the
ConfigMap's hash name, which restarts the api pod on the next apply.

Ticket files live in RustFS (`rustfs.yaml`, 20Gi volume, S3 keys from the `swefactory-env` secret).

Corporate CA certs (`certs/*.crt`) are baked into the images at build time, so build them with
those certs present.

Workers run as one pod per stage run (`RUNNER=k8s`), created by the API with the RBAC in `api.yaml`.
They pull `swefactory-worker` using the `ghcr-pull` secret.

## CI

`.github/workflows/images.yml` builds all three images on every PR (no push) and pushes them to
ghcr on `main` (`latest` + `sha-<short>`) and on `v*` tags. The repo's `certs/*.crt` are git-ignored,
so CI images are built without the corporate CA; that's fine for GitHub-hosted runners.
