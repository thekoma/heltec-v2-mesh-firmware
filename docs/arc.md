# Optional: a dedicated ARC runner scale set for this repository

By default the build job runs on GitHub-hosted `ubuntu-latest`, which is free
for public repositories. This page is for building on your own Kubernetes
cluster instead, with a self-hosted [Actions Runner Controller][arc] (ARC)
runner scale set: install it, then set the repository variable `BUILD_RUNNER`
to the scale set name. This repository is public, and GitHub warns against
self-hosted runners on public repositories: a workflow that runs untrusted
code would run it on your cluster. The workflow side is covered in the
README (no PR triggers on ARC jobs, read-only token, pinned actions). This page
covers the cluster side: a scale set that serves **only this repository**, in
its own namespace, with no Kubernetes permissions and no way into your
cluster network or LAN.

Checked against the `gha-runner-scale-set` chart **0.15.1** ([values.yaml][values]).

## What you need

- The ARC controller (`gha-runner-scale-set-controller`) already installed,
  watching all namespaces (the default).
- A GitHub App installed on this repository, with the permissions ARC
  documents for repository-level runners (Administration: read and write,
  Metadata: read). A fine-grained PAT works too, but ARC recommends a
  GitHub App.
- A CNI that enforces `NetworkPolicy` (Cilium, Calico, …). Flannel alone
  does not.

## 1. Namespace and credentials

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: arc-heltec-fw
  labels:
    pod-security.kubernetes.io/enforce: baseline
    pod-security.kubernetes.io/warn: restricted
---
apiVersion: v1
kind: Secret
metadata:
  name: github-app
  namespace: arc-heltec-fw
stringData:
  github_app_id: "<app id>"
  github_app_installation_id: "<installation id>"
  github_app_private_key: |
    -----BEGIN RSA PRIVATE KEY-----
    ...
```

Keep the real secret out of git (SOPS, External Secrets, Vault, …). The chart
reads the Secret from its own namespace only, so the scale set needs its own
copy even if other scale sets already have one.

The namespace uses `baseline`, not `restricted`, because the build installs apt
packages with `sudo`, which needs privilege escalation (see
[Hardening](#hardening)).

## 2. Helm values

```yaml
# helm upgrade --install heltec-v2-mesh-firmware \
#   oci://ghcr.io/actions/actions-runner-controller-charts/gha-runner-scale-set \
#   --version 0.15.1 --namespace arc-heltec-fw -f values.yaml

# Registered on this repository only, not on the account or an organization.
githubConfigUrl: https://github.com/<owner>/heltec-v2-mesh-firmware
githubConfigSecret: github-app

# The label used in `runs-on:`. Defaults to the Helm release name. Set the
# repository variable BUILD_RUNNER to the same value.
runnerScaleSetName: heltec-v2-mesh-firmware

# No idle pods: a runner exists only while a job runs. Two parallel builds at
# most (the workflow defaults to max-parallel 2, variable BUILD_MAX_PARALLEL).
minRunners: 0
maxRunners: 2

# containerMode is left unset ("none"): the job runs straight in the runner
# container. No dind sidecar (it would be privileged) and no kubernetes mode
# (it needs RBAC on pods and a volume claim). The chart then creates a service
# account with no permissions for the runner pods.

# Needed when the controller runs in another namespace, so the chart can bind
# the controller to this scale set's resources.
controllerServiceAccount:
  namespace: arc-system
  name: arc-gha-rs-controller

template:
  spec:
    # The runner never talks to the Kubernetes API.
    automountServiceAccountToken: false
    securityContext:
      seccompProfile:
        type: RuntimeDefault
    containers:
      - name: runner
        image: ghcr.io/actions/actions-runner:latest
        command: ["/home/runner/run.sh"]
        resources:
          # An ESP32 build: PlatformIO downloads a few GB of toolchains and
          # frameworks into ~/.platformio and compiles with one job per visible
          # CPU. Each compiler can take a few hundred MB, so the memory limit
          # is what keeps a large node from running the pod out of memory.
          requests:
            cpu: "2"
            memory: 4Gi
            ephemeral-storage: 15Gi
          limits:
            memory: 8Gi
            ephemeral-storage: 30Gi
```

The job also uses `actions/cache` and `actions/upload-artifact`, which talk
to GitHub's services over HTTPS. It needs nothing inside the cluster.

## 3. NetworkPolicy

Runner pods may reach DNS and the internet, and nothing else: not other pods,
not Services, not the nodes, not your LAN. Nothing may connect to them.

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: runners-internet-only
  namespace: arc-heltec-fw
spec:
  podSelector: {}           # every pod in the namespace: only runners live here
  policyTypes: [Ingress, Egress]
  ingress: []               # no inbound traffic
  egress:
    - to:                   # cluster DNS
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: kube-system
          podSelector:
            matchLabels:
              k8s-app: kube-dns
      ports:
        - { protocol: UDP, port: 53 }
        - { protocol: TCP, port: 53 }
    - to:                   # the internet, minus private and link-local ranges
        - ipBlock:
            cidr: 0.0.0.0/0
            except:
              - 10.0.0.0/8
              - 172.16.0.0/12
              - 192.168.0.0/16
              - 100.64.0.0/10   # CGNAT, also used by some overlays and VPNs
              - 169.254.0.0/16  # link-local, includes cloud metadata endpoints
        - ipBlock:
            cidr: ::/0
            except:
              - fc00::/7
              - fe80::/10
      ports:
        - { protocol: TCP, port: 443 }
        - { protocol: TCP, port: 80 }   # some apt mirrors still use plain HTTP
```

Notes:

- If your pod, Service or node addresses are outside the ranges above
  (public addresses on bare metal, for instance), add them to `except`.
- With Cilium, CIDR rules do not match cluster endpoints at all: pods and
  nodes are identified by labels, so `0.0.0.0/0` already leaves them out. The
  `except` list still matters for the LAN.
- The listener pod runs in the controller's namespace, not here, so this
  policy does not affect how jobs are picked up.

To check it, run a test pod in the namespace:

```sh
kubectl -n arc-heltec-fw run np-test --rm -it --image=curlimages/curl --restart=Never -- \
  sh -c 'curl -sS -o /dev/null -w "github %{http_code}\n" https://api.github.com;
         curl -sS -m 5 -k https://kubernetes.default.svc || echo "api blocked";
         curl -sS -m 5 http://192.168.1.1 || echo "lan blocked"'
```

## Hardening

The default above keeps `sudo` working in the runner image, because the
workflow installs the apt packages that upstream's build image installs. Those
packages are only needed for Meshtastic's native (Linux) targets: the ESP32
toolchain comes from PlatformIO. To run the pod without privilege escalation:

1. Set the repository variable `INSTALL_APT_PACKAGES` to `false`. The workflow
   then skips the apt step.
2. Add to the runner container:

   ```yaml
   securityContext:
     allowPrivilegeEscalation: false
     capabilities:
       drop: [ALL]
     runAsNonRoot: true
     runAsUser: 1001
   ```

3. Switch the namespace label to `pod-security.kubernetes.io/enforce: restricted`.

## Flux

With Flux, put the values under `spec.values` of a `HelmRelease` that points at
the `oci://ghcr.io/actions/actions-runner-controller-charts` repository, with
`releaseName: heltec-v2-mesh-firmware` and `targetNamespace: arc-heltec-fw`, and add the
Namespace, Secret and NetworkPolicy above to the same Kustomization.

[arc]: https://docs.github.com/en/actions/concepts/runners/actions-runner-controller
[values]: https://github.com/actions/actions-runner-controller/blob/gha-runner-scale-set-0.15.1/charts/gha-runner-scale-set/values.yaml
