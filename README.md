# image-mirror

Copies the third-party container images that Origin Cloud's managed
Kubernetes runs into `ghcr.io/origincloudhq/mirror`, pinned by digest.

## Why

Each zone has a management cluster that runs the customer control planes
(Kamaji, with a shared etcd pool), and the managed add-ons are installed into
every customer cluster. None of that may stop working because an upstream
registry is down, rate-limits us, or has a tag moved. So every such image is
pulled from our mirror, by digest, and this repository records which bytes
those are and shows that they are upstream's.

This repository only copies. It doesn't build images, and it doesn't cover
images that customers run themselves. The Origin cloud controller manager and
CSI driver are built by Origin and published by digest under
`ghcr.io/origincloudhq`, so they aren't mirrored. The upstream sidecars the
CSI driver runs next to it are.

## What is mirrored

[`images.yaml`](images.yaml) is the list. Each entry pins an upstream tag to
its multi-arch index digest, which must include `linux/amd64`:

| Component | Images |
|---|---|
| Kamaji | `clastix/kamaji` at the edge build the management cluster was tested with |
| kamaji-etcd chart | `quay.io/coreos/etcd` (server, and v3.5.6 for the chart's jobs), `cfssl/cfssl`, `clastix/kubectl` |
| cert-manager | controller, webhook, cainjector |
| Konnectivity | `kas-network-proxy/proxy-server`, `proxy-agent` |
| Cilium | agent, `operator-generic`, `cilium-envoy` |
| CoreDNS, metrics-server, kube-state-metrics | from `registry.k8s.io` |
| Cluster Autoscaler | `autoscaling/cluster-autoscaler` v1.35.3, v1.36.2 and v1.37.0, one release per Kubernetes minor below: the autoscaler's minor version is the cluster's |
| Origin CSI driver sidecars | `sig-storage/csi-provisioner`, `csi-attacher`, `csi-resizer`, `csi-snapshotter`, `csi-node-driver-registrar`, `livenessprobe` at the tags of the driver's `deploy/`, and `snapshot-controller` from the same external-snapshotter release |
| Kubernetes, three newest minors | kube-apiserver, kube-controller-manager, kube-scheduler, kube-proxy, plus the pause, etcd and CoreDNS versions kubeadm pins for that minor |

An image is mirrored to the upstream reference with the mirror prefix in front:

```
registry.k8s.io/kube-apiserver:v1.37.4
  -> ghcr.io/origincloudhq/mirror/registry.k8s.io/kube-apiserver:v1.37.4

docker.io/clastix/kamaji:26.12.2-edge
  -> ghcr.io/origincloudhq/mirror/docker.io/clastix/kamaji:26.12.2-edge
```

Consumers pull by digest, not by tag:
`ghcr.io/origincloudhq/mirror/registry.k8s.io/kube-apiserver:v1.37.4@sha256:f504…`.
The mirrored packages are public, so pulling needs no credentials.

## How the mirror works

[`.github/workflows/mirror.yaml`](.github/workflows/mirror.yaml) runs
[`scripts/mirror.py`](scripts/mirror.py):

- **Pull requests** check that `images.yaml` is well formed (no `latest`, no
  untagged entry, valid digests, known signers) and that every pinned digest
  is still what upstream serves for its tag. Nothing is copied.
- **Pushes to `main`** that change the list, the keys, the scripts or the
  workflow, a **daily** schedule, and manual runs then sync each image:
  1. Resolve the upstream tag. If upstream's digest differs from the pin,
     the image is reported as drift and **nothing is copied** for it.
  2. If upstream signs the image, verify the signature on `source@digest`
     with cosign, against the identity pinned under `signers` in
     `images.yaml`. If verification fails, nothing is copied.
  3. Copy `source@digest` to the mirror with `crane copy`. crane copies the
     index and every platform manifest byte for byte, so the digest is
     unchanged. An image the mirror already serves at the pinned digest is
     left alone.
  4. Resolve the mirrored tag anonymously. This checks that the package is
     public and serves the pinned digest.

  A failing image doesn't stop the others, but it fails the run, and the run
  summary lists each image's status. When the daily run fails, it opens an
  issue titled "Image mirror: daily run failed", or comments on the one
  already open.

Signatures checked:

| Upstream | Signature | Pinned identity |
|---|---|---|
| `registry.k8s.io` (Kubernetes, Konnectivity, CoreDNS, metrics-server, kube-state-metrics, Cluster Autoscaler, pause, etcd, CSI sidecars, snapshot-controller) | keyless, `.sig` tag | `krel-trust@k8s-releng-prod.iam.gserviceaccount.com` from `https://accounts.google.com` |
| Cilium agent and operator | keyless, sigstore bundle (OCI referrer) | `cilium/cilium` workflow `build-images-releases.yaml` at a release tag |
| Cilium Envoy | keyless, sigstore bundle (OCI referrer) | `cilium/proxy` workflow `build-envoy-images-release-base.yaml` on a release branch |
| cert-manager | Cloud KMS key, no transparency log | [`keys/cert-manager.pub`](keys/cert-manager.pub), SHA-512 |

Kamaji, `quay.io/coreos/etcd`, `cfssl/cfssl` and `clastix/kubectl` aren't
signed upstream. For those, the digest pin is the only check.

### First sync of a new image

The first time the workflow pushes an image, GitHub creates a package for it.
GHCR sometimes answers the first manifest push to a new package with `DENIED`,
because it hasn't yet given the workflow token write access to the package it
just created. The sync retries a copy that fails with `DENIED` twice, after
10 s and after 30 s, logging each retry; any other copy error fails the image
at once. The run then checks that the package can be read anonymously. If it can't, the
image is reported as `not public`, with a link to the package settings, where
an organization admin sets the visibility to public. The next run passes.

## Bumping an image

A bump is a pull request that changes `images.yaml`:

1. Find the digest for the new tag:

   ```sh
   scripts/digest.py quay.io/cilium/cilium:v1.20.6
   # sha256:…

   # several at once, printed as reference@digest
   scripts/digest.py registry.k8s.io/kube-apiserver:v1.37.5 registry.k8s.io/kube-proxy:v1.37.5

   # list the tags upstream has
   scripts/digest.py --tags registry.k8s.io/kube-apiserver
   ```

   `scripts/digest.py` uses only the Python standard library. It prints the
   digest that a pull by tag resolves to, and warns if there is no
   `linux/amd64` image.
2. Change `tag` and `digest` of the entry together. For a new Kubernetes
   minor, add its images and drop the oldest minor's, the Cluster
   Autoscaler's included. Take the pause, etcd
   and CoreDNS versions from `cmd/kubeadm/app/constants/constants.go` at
   that release. For Cilium, take the Envoy tag from the chart's
   `values.yaml` at that release; the chart also pins the Envoy digest, so
   you can cross-check it. For the CSI sidecars, take the tags from
   `deploy/controller.yaml` and `deploy/node.yaml` of
   `origincloudhq/csi-driver-origincloud` at its new release tag, and the
   snapshot-controller from the external-snapshotter release its
   csi-snapshotter comes from. For the Cluster Autoscaler, take the
   releases under "Tested versions" in the README of
   `origincloudhq/cluster-autoscaler-origincloud`.
3. If upstream changed how it signs, update the entry under `signers`.
4. Open the pull request. The `check` job verifies the new pins against
   upstream. After the merge, the sync copies them.

`scripts/mirror.py check` runs the same pull-request check locally. It needs
PyYAML. `python3 -m unittest discover -s scripts` runs the tests, which need
no network.

## Verifying a mirrored image against upstream

The mirror holds exactly upstream's bytes if the two digests are equal:

```sh
crane digest registry.k8s.io/kube-apiserver:v1.37.4
crane digest ghcr.io/origincloudhq/mirror/registry.k8s.io/kube-apiserver:v1.37.4
# both print the digest pinned in images.yaml
```

(`scripts/digest.py` gives the same answer without crane.) A digest is the
SHA-256 of the manifest, and the manifest names every layer by its own
digest. So equal digests mean identical content.

To check upstream's signature on that digest yourself, use the identity from
`images.yaml`:

```sh
cosign verify --new-bundle-format=false \
  --certificate-oidc-issuer https://accounts.google.com \
  --certificate-identity krel-trust@k8s-releng-prod.iam.gserviceaccount.com \
  registry.k8s.io/kube-apiserver@sha256:f5047cb8d8f62ba5839d6bdff81857c87674f456f32137c98d7e76265b3ed62f

cosign verify \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github\.com/cilium/cilium/\.github/workflows/build-images-releases\.yaml@refs/tags/v[0-9]+\.[0-9]+\.[0-9]+$' \
  quay.io/cilium/cilium@sha256:aa72499f075ad729947ea91b026218aceba24f1a8e4534bf36b8368c7c561526

cosign verify --new-bundle-format=false --insecure-ignore-tlog \
  --key keys/cert-manager.pub --signature-digest-algorithm sha512 \
  quay.io/jetstack/cert-manager-controller@sha256:9f4f96a33c7774cef24466fcd85031997531a03a8d117f151126baa8d1290dcc
```

The signatures stay upstream and aren't copied. A signature verified on the
upstream digest covers the mirrored image, because the mirrored image has the
same digest.
