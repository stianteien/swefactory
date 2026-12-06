# Kubernetes deploy (namespace `swefactory`)

Images come from GitHub Container Registry (`ghcr.io/stianteien/swefactory-{api,web,worker}`).
Owner is set to `stianteien`.

```sh
kubectl apply -f k8s/namespace.yaml
cp k8s/secrets.example.yaml k8s/secrets.yaml   # fill in, never commit
kubectl apply -f k8s/secrets.yaml
kubectl -n swefactory create configmap swefactory-workflow --from-file=workflow.yaml \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -k k8s/
kubectl -n swefactory port-forward svc/web 8080:80
```

Corporate CA certs (`certs/*.crt`) are baked into the images at build time, so build them with
those certs present.

Workers run as one pod per stage run (`RUNNER=k8s`), created by the API with the RBAC in `api.yaml`.
They pull `swefactory-worker` using the `ghcr-pull` secret.

## CI

`.github/workflows/images.yml` builds all three images on every PR (no push) and pushes them to
ghcr on `main` (`latest` + `sha-<short>`) and on `v*` tags. The repo's `certs/*.crt` are git-ignored,
so CI images are built without the corporate CA; that's fine for GitHub-hosted runners.
