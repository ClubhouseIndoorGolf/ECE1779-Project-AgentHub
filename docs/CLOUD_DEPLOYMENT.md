# Cloud deployment and delivery

See [cloud OpenAI configuration](CLOUD_OPENAI.md) for secret provisioning and provider
rollout, and [browser sessions](BROWSER_SESSIONS.md) for persistent login.

Use the staged procedure for initial installation and the approved rolling workflow for application releases. For backups, restore drills and host alerts, see the [cloud operations runbook](CLOUD_OPERATIONS.md). Historical local results are in the [Swarm validation report](../deploy/swarm/LOCAL_VALIDATION.md).

## Architecture and prerequisites

Use two Linux DigitalOcean Droplets in the same region and VPC: one Swarm manager
and one worker, with the same CPU architecture. CI currently builds **linux/amd64**.
Both nodes run the same API and worker image. Swarm's overlay network provides
`db` service discovery; its ingress routing mesh publishes the API port on both
nodes. Spread preferences encourage one API and worker replica per node but do
not guarantee placement. PostgreSQL has one replica pinned to the only node
with `agenthub.db=true`; a DigitalOcean Volume is mounted on that node.

The automation runs **on the native Linux manager**, using its local Unix-socket
Docker context, Bash 4+, Python 3.10+, Docker CLI/Engine, GNU `timeout`, `flock`, `findmnt`,
`mountpoint`, `readlink`, `find`, and SSH. Use a privileged deployment account
that can inspect Docker and read the PostgreSQL directory. Docker access is
effectively administrative access. Arrange permissions on the shared lock file.
`WORKER_SSH` must be a preverified SSH alias/user@host, with noninteractive
authentication, known host keys, Bash as the remote command shell, and the same
Docker/storage inspection permissions. The scripts never accept new host keys.

Online automation intentionally rejects Docker Desktop, Git Bash and remote
Docker contexts: their daemon filesystem is not the shell's filesystem. The
[Milestone 1 runbook](../deploy/swarm/README.md) remains the Desktop procedure.
Offline checks work on Windows; the consolidated rehearsal below uses separate
native Linux VMs. Do not point the new apply command at the running M1 stack.

## Private networking and node setup

Provisioning and the following commands are operator steps for a later approved
deployment. Review DigitalOcean's current network and storage configuration first.

| Port | Allowed source/destination |
| --- | --- |
| TCP 22 | Operator to each node; manager to worker for inspection |
| TCP 2377 | Worker private IP to manager private IP (Swarm control) |
| TCP/UDP 7946 | Only the two node private IPs (discovery) |
| UDP 4789 | Only the two node private IPs (overlay traffic) |
| TCP 18000, or configured API port | Deny public access on both nodes. Caddy and SSH use loopback |
| TCP 80 and 443 | Public to the manager only when serving a domain |
| TCP 5432 | Never published on either host |

Apply these restrictions with DigitalOcean Cloud Firewalls and appropriate host
rules. Docker-published ports can bypass ordinary UFW rules; verify reachability
externally. Do not expose the Docker API or Swarm ports to the public Internet.
Use HTTPS or an SSH tunnel for HTTP Basic authentication. Swarm overlay traffic stays within the VPC and uses plaintext in this stack.

The API must recover the client address through Caddy and the Swarm routing mesh
so registration/recovery limits are per client, not shared by the ingress peer.
Caddy overwrites incoming `X-Forwarded-For`. The API's `FORWARDED_ALLOW_IPS` defaults
to `127.0.0.1,10.0.0.0/24` (Docker's default ingress subnet). Before deployment,
check `docker network inspect ingress --format '{{range .IPAM.Config}}{{.Subnet}}{{end}}'`.
For a custom ingress subnet, set `FORWARDED_ALLOW_IPS` in `.env.cloud` to loopback
and that actual CIDR; fresh deployments and rolling API updates both apply it.
For an existing Manager, complete the [pre-rollout upgrade](#upgrade-an-existing-manager-before-the-account-release)
before merging this release. Sending a new image digest does **not** update the
installed Manager scripts, delivery config or Caddyfile. The updated delivery
entry point rejects missing or mismatched ingress trust instead of assuming the
default subnet, and rolling updates also reconcile `BOOTSTRAP_USERNAME`.
Do not use `*`, public client networks or the entire private address space.
This trusts the controlled proxy-to-ingress path, not an end-user header: keep
the published API port inaccessible to public clients on **every** Swarm node.
An SSH tunnel is privileged direct access and must be restricted to operators.

On the intended manager, after Docker installation (substitute real private IPs):

```bash
docker context show
docker info --format '{{.Swarm.LocalNodeState}}'
docker swarm init --advertise-addr MANAGER_PRIVATE_IP --data-path-addr MANAGER_PRIVATE_IP
```

Privately transfer the worker join command from `docker swarm join-token worker`;
do not paste the join token into reports, history or source control. On the worker,
run it with `--advertise-addr WORKER_PRIVATE_IP --data-path-addr WORKER_PRIVATE_IP`.
Then on the manager:

```bash
docker node ls
docker node update --label-add agenthub.node=manager --label-add agenthub.db=true MANAGER_NODE_ID
docker node update --label-add agenthub.node=worker WORKER_NODE_ID
```

Exactly one node may carry the database label. Its storage must already be mounted.
Do not move the label to an empty directory on another node to recover a database.

## Persistent DigitalOcean Volume

Attach the Volume to the designated database Droplet in the same region. Follow
the [DigitalOcean mount procedure](https://docs.digitalocean.com/products/volumes/how-to/mount-unmount/)
for the actual device and filesystem. **Do not format an existing Volume.** Record
its filesystem UUID and use a persistent mount such as `/mnt/agenthub-volume`.
Use an appropriate UUID-based `/etc/fstab` entry. Arrange a Docker systemd mount
dependency (for example `RequiresMountsFor=/mnt/agenthub-volume`) so database tasks
cannot start against the root disk when the Volume is absent after reboot.
Review and test this host configuration separately; these scripts do not install it.

Only after mounting, create the intended empty `postgres` subdirectory for a fresh
deployment. Reuse the existing directory for subsequent releases. Never clear it
to make a check pass. Useful read-only checks on that node:

```bash
mountpoint /mnt/agenthub-volume
findmnt -n -o SOURCE,UUID,TARGET,OPTIONS --target /mnt/agenthub-volume/postgres
```

Set `POSTGRES_VOLUME_MOUNT`, `POSTGRES_VOLUME_UUID` and `POSTGRES_DATA_PATH` to
these actual values. Preflight requires a canonical directory on the exact mounted,
writable filesystem, with either no contents or `PG_VERSION=17`. This is a mount
check, not a backup, integrity check or test of available disk capacity. It also
rejects other services/containers whose bind mounts overlap this data directory.
Volume mount persistence remains a host responsibility after preflight finishes.

## Image delivery and registry access

Pull requests run **Backend CI** with read-only repository access. A push to
protected `main` starts **Release runtime image**, which calls Backend CI once for
the resulting commit. This covers browser tests, both Swarm configurations,
offline deployment tests, lint, isolated PostgreSQL tests and a fixed-mode
Compose smoke. CI builds local images to exercise the application. Once every
check passes, the publisher loads the smoke-tested runtime from the same run,
builds the release image by adding OCI source and revision labels, and pushes:

```text
ghcr.io/<lowercase-owner>/<lowercase-repository>/backend:sha-<full-commit>-run-<run-id>-<attempt>
```

Independent PR review authorizes the release. Publication requires both the
merged-commit CI result and verified PR evidence. A successful main push run
then deploys automatically. Manual dispatch on main also supports publish-only
(the manual default) and deploy retries with the same gates. Manual rollback
uses the recorded previous digest and requires Environment approval. Only the publishing job has
`packages: write`; authentication uses the short-lived `GITHUB_TOKEN` via stdin.
The archive contains the runtime image, not the test image or generated `.env`.
The artifact expires after one day. Only the release caller requests it.
The publisher pulls the GHCR digest and checks its image ID against the local
release before passing the digest to delivery. The workflow
must be present on the default branch for normal manual triggering in GitHub's UI.
Repository/package policy must permit publication. See
[GHCR authentication](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry).

Use the **digest** printed in the successful release summary for `AGENTHUB_IMAGE`.
Tags are versioned for traceability but a registry administrator can still overwrite
them. Select and record a tested official PostgreSQL **17** image digest separately.
Do not upgrade PostgreSQL with this application deployment script: it refuses a
different database image on an existing stack, even within major version 17.

For private GHCR images, log in on each node using a read-only package credential
through `docker login ghcr.io --password-stdin`; never place it in configuration
or command arguments. The manager must be logged in for manifest checks and
`--with-registry-auth`. For initial installation, pre-pull both exact image references on **both** nodes:

```bash
docker pull "$AGENTHUB_IMAGE"
docker pull "$POSTGRES_IMAGE"
```

Preflight does not pull or build anything. It checks registry manifests, cached
images on each node, architecture compatibility and PostgreSQL major version.
Application image behavior is verified by CI and later smoke checks. Renew
expiring registry credentials before future deployments or rescheduling.

## Configuration and secrets

From a reviewed checkout on the manager:

```bash
cp deploy/swarm/config.example.env .env.cloud
# Edit only non-secret settings and replace every placeholder in .env.cloud.
set -a
source .env.cloud
set +a
```

This is a trusted shell configuration, not untrusted input. `source` executes it.
Do not enable shell tracing or print rendered stack configuration. The example
contains secret **names**, never secret values. Store the real independent database
and developer passwords privately. Create the corresponding Swarm secrets once,
using a hidden prompt and stdin on the manager (repeat with a different password
and `$BOOTSTRAP_PASSWORD_SECRET`):

```bash
read -r -s -p 'Database password: ' secret_value; printf '\n'
test -n "$secret_value" && printf '%s' "$secret_value" | docker secret create "$DB_PASSWORD_SECRET" -
unset secret_value
```

Use strong independently generated passwords from a password manager. Do not
save secrets in shell history, CI artifacts or deployment reports. Do not delete
or overwrite existing secrets. Existing PostgreSQL initialization does not reset
database passwords, and bootstrap preserves existing account passwords. Secret
rotation needs a separate coordinated procedure; changing names alone is unsafe.

## Approved rolling releases and rollback

After the team approves moving production authorization to PR review, the Owner
records that decision and configures the controls below. Finish the
[Manager initialization](#one-time-manager-initialization) and provision both
environments before merging this workflow. Provisioning the deploy-only key
in `production-auto` enables unattended delivery.

| GitHub setting | Required configuration |
| --- | --- |
| Branch protection or ruleset for `main` | Require pull requests, independent approving review, dismissal of stale approvals, up-to-date branches and the PR check `containers-and-tests` from GitHub Actions (workflow **Backend CI**). Apply to admins, disallow bypass, force pushes and deletions. The post-merge publish/delivery jobs run only after merge. |
| Environment `production-auto` | Allow only the selected branch `main` (no tags). Configure zero required Environment reviewers and no wait timer. Supply the **deploy-only** SSH key here. |
| Existing Environment `production` | Reserve for manual rollback. Allow only the selected branch `main`, configure required reviewers, prevent self-review and disable administrator bypass. Confirm the repository plan supports these protections. Supply the **rollback-only** SSH key here. |
| Secrets in each Environment | Set `DELIVERY_SSH_KEY` to that environment's distinct private key. Set `DELIVERY_KNOWN_HOSTS` to the independently verified `agenthub-manager ssh-ed25519 <host-public-key>` line. Keep both private keys out of repository and organization secrets. |
| Variable in each Environment | Set `DELIVERY_SSH_TARGET=<delivery-user>@201.79.149.128`. Match the account in the Manager setup. |
| Repository variable | `DELIVERY_RUNNER` selects a trusted Linux runner with Bash, OpenSSH, gh, Python 3 and approved SSH egress. The default is `ubuntu-latest`. Allowlist the runner's egress at the Manager firewall. Keep a private delivery runner isolated from untrusted PR workloads. |
| Actions and GHCR | Enable Actions and allow this repository to publish the backend package with its job-scoped `GITHUB_TOKEN` (`packages: write`). Grant the repository Actions write access on an existing package if needed. Keep SSH credentials environment-scoped and database, OpenAI and Spaces credentials on the hosts. |

Once the two restricted environments exist, the Owner can generate and load
their noninteractive keys from a trusted workstation. Use a new private
directory outside the checkout and the Owner's authenticated GitHub CLI.
Transfer only the two `.pub` files to the Manager for step 4 below.

```bash
set -euo pipefail
umask 077
mkdir -m 0700 "$HOME/agenthub-delivery-keys"
cd "$HOME/agenthub-delivery-keys"
for operation in deploy rollback; do
  ssh-keygen -t ed25519 -N '' -f "agenthub-$operation"
done
gh secret set DELIVERY_SSH_KEY --repo RavenHu001/ECE1779-Project-AgentHub --env production-auto < agenthub-deploy
gh secret set DELIVERY_SSH_KEY --repo RavenHu001/ECE1779-Project-AgentHub --env production < agenthub-rollback
```

For the root-based Manager example below, use the existing operator login
with its independently verified host key to transfer the public halves.

```bash
scp -o StrictHostKeyChecking=yes agenthub-deploy.pub agenthub-rollback.pub root@201.79.149.128:/root/
```

Once the Manager operator supplies the alias line and fingerprint from its
trusted console, verify the fingerprint and save the alias line alone in
`manager.known_hosts`. From the same Owner workstation, configure the target
and pin in both environments. Use the approved delivery account and runner
label. On the first open PR, confirm the required check appears and passes
before merging. [GitHub CLI required checks](https://cli.github.com/manual/gh_pr_checks)

```bash
set -euo pipefail
repo=RavenHu001/ECE1779-Project-AgentHub
ssh-keygen -lf manager.known_hosts
read -rp 'Approved Manager SSH account: ' delivery_user
for environment in production-auto production; do
  gh variable set DELIVERY_SSH_TARGET --repo "$repo" --env "$environment" --body "$delivery_user@201.79.149.128"
  gh secret set DELIVERY_KNOWN_HOSTS --repo "$repo" --env "$environment" < manager.known_hosts
done
read -rp 'Linux runner label with approved SSH egress: ' runner_label
gh variable set DELIVERY_RUNNER --repo "$repo" --body "$runner_label"
read -rp 'Open PR number targeting main: ' pr_number
gh pr checks "$pr_number" --repo "$repo" --required
```

At PR review, check migration compatibility with both application versions,
capacity for one start-first task and backup readiness. Require a repository
writer other than the PR author to approve the final PR head. Protect changes
to workflows, authorization code, Manager scripts and migrations through the
same rules. GitHub enforces the PR status check at merge. After merge, the
release separately runs CI on the resulting commit. A read-only job checks
that main is protected, the release SHA is the merge result of exactly one PR
into this repository's main, and an independent human writer approved that
PR head before merge. It accounts for dismissed and superseded decisions.
A direct push without matching evidence fails before publication. API errors
fail closed. See [GitHub PR reviews](https://docs.github.com/en/rest/pulls/reviews#list-reviews-for-a-pull-request).

After publication the runner rechecks the tip of protected main immediately
before SSH. If main advanced, the newer release takes over. Deploy and rollback
share one queue with cancellation disabled. A new merge cannot interrupt an
active migration.
The Manager lock also excludes backups and staged deployments. If the lock is
busy, resolve contention and use a **fresh** main deploy dispatch for recovery.
A fresh deploy retry requires the same PR proof, CI and current main SHA.
Rollback requires a fresh dispatch and an independent review of that run
in `production`. Re-running a rollback with an old approval fails.
See [environment protections](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)
and [workflow concurrency](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency).

Under the shared lock, the manager verifies the existing stack, records the
healthy baseline and runs one candidate setup task while the old apps serve.
An API or worker service with a prior `rollback_completed` can pass baseline
validation when all expected replicas are healthy and running the baseline digest.
After a successful exit and scale-down of setup, it rolls API then worker, one
replica at a time. Each gate checks the actual task digest and container health.
The final monitor checks API/database connectivity, the configured reply mode
and both nodes. Verify public HTTPS with the read-only health probe below.
The fixed-mode write smoke belongs on a rehearsal stack.
[Swarm service update options](https://docs.docker.com/reference/cli/docker/service/update/)

The private `/var/lib/agenthub-delivery/<stack>.release` file contains
`phase previous-image candidate-image`. A timeout or failed health gate
leaves recovery information there. For **pending** or **deployed**, dispatch
**rollback** on `main` with the recorded previous `sha256:…` digest and obtain
independent approval in `production`. This rolls only API and worker and repeats the health
checks. It preserves the applied schema and keeps setup dormant. A second
deployment is blocked during a pending rollout. Swarm tasks can continue
after an SSH disconnect.

For **migrating**, inspect setup history, exit status and Alembic state on the
manager. Both automated actions stop until an operator resolves the migration,
verifies backward compatibility, returns setup to zero and confirms the old
app digests are healthy. Archive the interrupted record under the deployment
lock before a fresh approved dispatch. Use the staged maintenance procedure
for incompatible changes. Keep the bootstrap configuration's application
digest synchronized with the healthy release before using that procedure.

## One-time Manager initialization

These commands target the existing `agenthub` stack on `201.79.149.128`.
Use the existing privileged deployment identity with its verified
`agenthub-worker` alias and registry logins. The example assumes root already
has key-only SSH access and uses **two new, command-restricted keys** for Actions.
For a dedicated Unix delivery account, set the GitHub target accordingly,
install the key in that user's authorized keys, and grant it read access to
the config and PG directory, Docker/worker access and write access to the
release-state directory and existing shared lock. Keep scripts and config
root-owned. Preserve the site's SSH policy.

**1. Install the reviewed files.** In a root Bash session, use the full SHA
of the reviewed CD revision available in this checkout (or fetch the reviewed
branch first). Install this revision before merging the first automatic release. Repeat the script
installation during a quiet window when a later release changes Manager code.

```bash
set -euo pipefail
set +x
umask 077
cd /root/ECE1779-Project-AgentHub
read -rp 'Reviewed full Git commit: ' revision
[[ $revision =~ ^[a-f0-9]{40}$ ]]
git cat-file -e "$revision^{commit}"
install -d -m 0755 /opt/agenthub
git archive "$revision" deploy/scripts deploy/swarm | tar -x --no-same-owner -C /opt/agenthub
install -d -m 0700 /etc/agenthub-delivery /var/lib/agenthub-delivery
```

**2. Build the trusted config from the existing installation.** Use the
controlled `.env.cloud` for the database, Volume, port and lock. Read only the
current model and mounted secret **name** from the worker. Confirm
`DEPLOY_LOCK_PATH` also matches the backup service. Run this block once for an
absent config. If one exists, review it privately and reconcile the settings.

```bash
(
  set -euo pipefail
  set +x
  umask 077
  cd /root/ECE1779-Project-AgentHub
  source .env.cloud
  [[ $STACK == agenthub ]]
  IMAGE_REPOSITORY=ghcr.io/ravenhu001/ece1779-project-agenthub/backend
  AGENTHUB_IMAGE=$(docker service inspect -f '{{.Spec.TaskTemplate.ContainerSpec.Image}}' agenthub_api)
  [[ ${AGENTHUB_IMAGE%@*} == "$IMAGE_REPOSITORY" && ${AGENTHUB_IMAGE##*@} =~ ^sha256:[a-f0-9]{64}$ ]]
  [[ $(docker service inspect -f '{{.Spec.TaskTemplate.ContainerSpec.Image}}' agenthub_worker) == "$AGENTHUB_IMAGE" ]]
  REPLY_MODE=openai
  OPENAI_MODEL=$(docker service inspect -f '{{json .Spec.TaskTemplate.ContainerSpec.Env}}' agenthub_worker |
    python3 -c 'import json,sys; print(dict(v.split("=",1) for v in json.load(sys.stdin))["OPENAI_MODEL"])')
  OPENAI_API_KEY_SECRET=$(docker service inspect -f '{{range .Spec.TaskTemplate.ContainerSpec.Secrets}}{{if eq .File.Name "openai_api_key"}}{{println .SecretName}}{{end}}{{end}}' agenthub_worker)
  API_REPLICAS=2 WORKER_REPLICAS=2 WORKER_SSH=agenthub-worker
  IMAGE_MODE=registry STORAGE_MODE=volume DEPLOY_TIMEOUT=900
  DEPLOY_LOCK_PATH=${DEPLOY_LOCK_PATH:-/var/lock/agenthub-deploy.lock}
  API_PUBLISHED_PORT=${API_PUBLISHED_PORT:-18000}
  source /opt/agenthub/deploy/scripts/rollout.sh
  require_ingress_proxy_trust
  configure
  verify_live_provider
  set -o noclobber
  for name in STACK IMAGE_REPOSITORY AGENTHUB_IMAGE POSTGRES_IMAGE POSTGRES_DB POSTGRES_USER \
    BOOTSTRAP_USERNAME DB_PASSWORD_SECRET BOOTSTRAP_PASSWORD_SECRET POSTGRES_DATA_PATH \
    POSTGRES_VOLUME_MOUNT POSTGRES_VOLUME_UUID API_PUBLISHED_PORT DEPLOY_LOCK_PATH \
    API_REPLICAS WORKER_REPLICAS WORKER_SSH IMAGE_MODE STORAGE_MODE DEPLOY_TIMEOUT \
    REPLY_MODE OPENAI_MODEL OPENAI_API_KEY_SECRET FORWARDED_ALLOW_IPS; do
    printf '%s=%q\n' "$name" "${!name}"
  done > /etc/agenthub-delivery/config
)
```

**3. Verify prerequisites as the delivery identity.** If GHCR is private and
the logins are missing, authenticate interactively on both nodes with a
read-only package credential via `docker login ghcr.io --password-stdin`.
Preflight expects both pinned baseline images cached on both nodes. Pull missing
digests using the image delivery commands above. Confirm a recent successful
Spaces backup in the existing operations records.

```bash
set -a
source /etc/agenthub-delivery/config
set +a
ssh -o BatchMode=yes -o StrictHostKeyChecking=yes agenthub-worker docker info --format '{{.Swarm.NodeID}}'
bash /opt/agenthub/deploy/scripts/preflight.sh --check
python3 /opt/agenthub/deploy/scripts/monitor.py --stack agenthub --expected-nodes 2 \
  --api-replicas 2 --worker-replicas 2 --reply-mode openai --url "http://127.0.0.1:$API_PUBLISHED_PORT"
curl -fsS https://201-79-149-128.sslip.io/health
systemctl list-timers agenthub-backup.timer
```

**4. Enroll operation-specific keys.** Use the public halves supplied by the
Owner at `/root/agenthub-deploy.pub` and `/root/agenthub-rollback.pub`.
If upgrading an existing installation,
install the updated rollout script and replace the old delivery credential.
The old forced command without an operation argument will fail closed. Retire
its authorized-key entry after cutover, preserving unrelated operator keys.
From a trusted console obtain the Manager host-key fingerprint and alias line.

```bash
install -d -m 0700 /root/.ssh
touch /root/.ssh/authorized_keys
chmod 0600 /root/.ssh/authorized_keys
deploy_fp=$(ssh-keygen -lf /root/agenthub-deploy.pub | awk '{print $2}')
rollback_fp=$(ssh-keygen -lf /root/agenthub-rollback.pub | awk '{print $2}')
[[ -n $deploy_fp && -n $rollback_fp && $deploy_fp != "$rollback_fp" ]]
for operation in deploy rollback; do
  read -r key_type key_body _ < "/root/agenthub-$operation.pub"
  [[ $key_type == ssh-ed25519 ]]
  entry="restrict,command=\"/usr/bin/timeout --kill-after=10s 55m /bin/bash /opt/agenthub/deploy/scripts/rollout.sh $operation\" $key_type $key_body"
  grep -Fqx -- "$entry" /root/.ssh/authorized_keys || printf '\n%s\n' "$entry" >> /root/.ssh/authorized_keys
done
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
awk '{print "agenthub-manager", $1, $2}' /etc/ssh/ssh_host_ed25519_key.pub
```

At this point installation is complete. A normal main release pulls the
candidate on both nodes and uses the existing rollout. Database, Volume, Caddy,
Spaces schedules and Swarm secret provisioning stay under their existing
operational procedures.

## Public HTTPS or SSH-only access

Without a public domain, leave Caddy disabled, keep ports 80/443 closed and
use `ssh -N -L 127.0.0.1:18000:127.0.0.1:18000 user@manager`.
With a domain, point its A record (and AAAA only for working IPv6) to the
manager. Allow TCP 80/443 there and deny public access to the Swarm API port
on **both** nodes. Install the official Caddy 2 systemd package and preserve
its writable data directory across restarts for certificates and renewal.
[Caddy automatic HTTPS](https://caddyserver.com/docs/automatic-https)

Install [Caddyfile](../deploy/caddy/Caddyfile) at `/etc/caddy/Caddyfile`.
Use `sudo systemctl edit caddy` to supply the following drop-in, substituting
one public DNS hostname and the deployed API port.

```ini
[Service]
Environment=AGENTHUB_DOMAIN=agenthub.example.org
Environment=API_PUBLISHED_PORT=18000
```

```bash
sudo -u caddy env AGENTHUB_DOMAIN=agenthub.example.org API_PUBLISHED_PORT=18000 \
  caddy validate --config /etc/caddy/Caddyfile
sudo systemctl daemon-reload
sudo systemctl enable caddy
sudo systemctl restart caddy
curl -sSI http://agenthub.example.org/health
curl -fsS https://agenthub.example.org/health
```

Expect a 308 redirect and then healthy API/database JSON. Caddy flushes
`text/event-stream` responses immediately. Use the HTTPS origin in the
authenticated SSE replay check and verify event arrival and reconnect cursor.
Inspect `journalctl -u caddy` for issuance/renewal and verify the public
certificate chain and expiration after rollout. [Caddy streaming](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy#streaming) · [SSE verification](LIVE_UPDATES.md)

## Upgrade an existing Manager before the account release

**Complete this operator step before merging the account/recovery PR or sending
its first deployment digest.** Actions sends only an image digest to the already
installed forced command; it cannot update `/opt/agenthub` from the image. Keep
automatic releases paused operationally until this step is verified. No SSH key
replacement or database change is needed for this upgrade.

Use a reviewed checkout of the candidate revision on the Manager. In `.env.cloud`,
set `FORWARDED_ALLOW_IPS` to `127.0.0.1` plus the **actual** ingress CIDR, including
custom subnets. Obtain the canonical value with the candidate code:

```bash
source deploy/scripts/common.sh
ingress_proxy_trust
```

Reconcile that one non-secret setting privately in `.env.cloud`; do not print
the whole file. Then, as the same privileged operator used for initialization,
install the reviewed scripts and carry the setting into the existing trusted
delivery config while holding the shared backup/deployment lock:

```bash
set -euo pipefail
set +x
umask 077
cd /root/ECE1779-Project-AgentHub
read -rp 'Reviewed full Git commit: ' revision
[[ $revision =~ ^[a-f0-9]{40}$ ]]
git cat-file -e "$revision^{commit}"
source /etc/agenthub-delivery/config
exec 9>>"$DEPLOY_LOCK_PATH"
flock -n 9 || { echo 'Another backup or deployment is active'; exit 1; }

stage=$(mktemp -d /opt/agenthub-manager.XXXXXX)
git archive "$revision" deploy/scripts deploy/swarm deploy/caddy | tar -x --no-same-owner -C "$stage"
source "$stage/deploy/scripts/common.sh"
FORWARDED_ALLOW_IPS=$(unset FORWARDED_ALLOW_IPS; source .env.cloud; printf '%s' "${FORWARDED_ALLOW_IPS:-}")
require_ingress_proxy_trust

backup=$(mktemp -d /var/lib/agenthub-delivery/manager-upgrade.XXXXXX)
cp -a /opt/agenthub/deploy "$backup/deploy"
cp -p /etc/agenthub-delivery/config "$backup/config"
config_tmp=$(mktemp /etc/agenthub-delivery/config.XXXXXX)
sed '/^FORWARDED_ALLOW_IPS=/d' /etc/agenthub-delivery/config > "$config_tmp"
printf 'FORWARDED_ALLOW_IPS=%q\n' "$FORWARDED_ALLOW_IPS" >> "$config_tmp"
chmod 0600 "$config_tmp"
cp -a "$stage/deploy/scripts/." /opt/agenthub/deploy/scripts/
cp -a "$stage/deploy/swarm/." /opt/agenthub/deploy/swarm/
mv -fT "$config_tmp" /etc/agenthub-delivery/config
cmp "$stage/deploy/scripts/rollout.sh" /opt/agenthub/deploy/scripts/rollout.sh
cmp "$stage/deploy/scripts/common.sh" /opt/agenthub/deploy/scripts/common.sh
source /opt/agenthub/deploy/scripts/rollout.sh
source /etc/agenthub-delivery/config
require_ingress_proxy_trust
printf '%s\n' "$revision" > /opt/agenthub/manager-revision
flock -u 9
```

The backup retains the prior scripts/config if installation is interrupted; do
not send a deployment request until both comparisons and the trust check pass.
Keep the shared account name in the delivery config aligned with the existing
bootstrap account. The new API guard protects that configured name, including
non-default grader usernames.

Reconcile the reviewed `deploy/caddy/Caddyfile` with `/etc/caddy/Caddyfile`,
preserving site-specific settings. Its upstream must replace `X-Forwarded-For`
with `{remote_host}`. Validate and reload Caddy using the existing domain/port
environment and the [HTTPS procedure](#public-https-or-ssh-only-access); the image
rollout does not install this host file. Keep the published API port blocked
from public clients on every node.

Repeat the delivery-identity preflight from initialization, then allow the
reviewed application rollout. Afterward verify the API service's
`FORWARDED_ALLOW_IPS` equals `ingress_proxy_trust` and its `BOOTSTRAP_USERNAME`
equals the delivery config. Use narrow `docker service inspect` templates for
these two non-secret values, not a dump of the full service environment.

Rehearse the upgrade on a disposable stack with a **custom ingress CIDR**, old
installed Manager files and a delivery config lacking proxy trust. Confirm the
updated entry point refuses that stale config before any rollout. After updating
the scripts/config and rolling the existing API replicas, use two distinct
client addresses through Caddy: exhausting one client's registration allowance
must not block the other; caller-supplied forwarding headers must not bypass the
limit. Verify the database counters use those actual client addresses across
replicas. Do not exhaust registration limits from a shared production/grader IP.

## Initial installation and planned downtime

These scripts reuse `deploy/swarm/stack.yaml`; they do not generate another stack
or rely on `depends_on`. They never create Swarm, labels, storage, secrets or cloud
resources. Plan mode parses the stack locally without contacting the daemon,
registry or SSH hosts. Online preflight is read-only.

```bash
bash deploy/scripts/preflight.sh --plan
bash deploy/scripts/deploy.sh --plan
bash deploy/scripts/preflight.sh --check
# Run only during the approved deployment/rehearsal window:
bash deploy/scripts/deploy.sh --apply
```

Apply acquires a nonblocking manager-local `flock`, shared across operators and
checkouts, then repeats preflight under the lock. All operators must use the same
`DEPLOY_LOCK_PATH` and this script. Manual Swarm commands bypass the lock; do not
mix manual migration/deploy operations with automation. This two-node design
supports exactly one manager. It is not a distributed migration lock.

The sequence is:

1. Deploy the unchanged stack with API, worker and setup replicas zero. On an
   existing deployment this intentionally causes downtime. Wait for previous
   application/setup tasks to terminate, and for the sole DB task to be healthy.
2. Snapshot historical setup task IDs. Force one setup task with restart disabled.
   It executes `alembic upgrade head` followed by `python -m app.manage bootstrap`.
   Only a new task reaching `complete` with exit code zero counts as success;
   stale successes, multiple new tasks, failure and timeout do not.
3. Return setup to zero, wait for its tasks to stop and check the final task history.
   If another new task appears or the history query fails, API and worker stay at
   zero. Inspect the migration state before retrying. On success, scale API and
   worker to the requested counts and verify every
   desired task is running and container-healthy on its actual node. Paused updates
   fail. Default timeout is 300 seconds per wait, adjustable for slower hosts.

Shutdown, setup-completion and health waits bound each Docker/SSH query by the
remaining `DEPLOY_TIMEOUT` budget and reject successful results received after
the deadline. A stuck query gets at most one additional second before forced
termination. This is a per-wait budget, not a timeout for the entire deployment.

On migration failure/timeout the script stops, leaves applications at zero and
leaves setup armed so a later invocation refuses to rerun it blindly. It neither
deletes data nor rolls back a schema. Inspect task history/logs privately, determine
whether setup is still executing or partially succeeded, and obtain a reviewed
recovery decision. Only after resolving the cause and confirming no setup task is
active should an operator return setup to zero. A subsequent apply deliberately
runs setup again; Alembic's applied revisions and bootstrap's existing-user behavior
help, but do not make arbitrary failed migrations safe to retry. Killing the
deployment shell does not cancel an already scheduled setup task.

Application convergence failure can leave partial replicas running; the script
reports failure without destructive recovery. Queue/lease state remains in the
database. This procedure does not prove recovery of an interrupted in-flight job.

## Verification and saved history

Read service/task state on the manager; inspect logs privately if needed:

```bash
docker stack services "$STACK"
docker service ps --no-trunc "${STACK}_db"
docker service ps --no-trunc "${STACK}_setup"
docker service ps --no-trunc "${STACK}_api"
docker service ps --no-trunc "${STACK}_worker"
```

From the operator workstation, open an SSH tunnel using a free local port:

```bash
ssh -N -L 18000:127.0.0.1:18000 agenthub-manager
```

`smoke.py` uses only the standard library and the existing HTTP API. Set
`SMOKE_USERNAME` and either `SMOKE_PASSWORD_FILE` (a private file outside the repo)
or `SMOKE_PASSWORD` in the process environment; do not pass a password on the CLI.
Use the existing account password, which may differ from a newer bootstrap secret.
It rejects plain HTTP except on loopback, refuses redirects, and disables ambient
HTTP proxies. Never publish the API without transport protection.

```bash
python3 deploy/scripts/smoke.py --plan
# Create the parent directory privately, outside the repository, first.
python3 deploy/scripts/smoke.py --write --record "$HOME/agenthub-validation/release-1.json"
python3 deploy/scripts/smoke.py --verify-state "$HOME/agenthub-validation/release-1.json"
```

Write mode creates exactly one synthetic conversation and job, repeats the same
submission key, waits for completion, and compares two complete history reads.
It requires fixed mode to avoid model calls. The receipt stores IDs, endpoint,
account name, message count and a canonical SHA-256 of every returned message
field, including content and timestamps; it contains no password or message text.
It is created exclusively with mode 0600 on Linux. Protect it with Windows ACLs
when using Windows. An existing receipt is never overwritten. Failed runs leave
an incomplete checkpoint when possible; do not automatically repeat a conversation
creation after an ambiguous network failure.

`--verify-state` sends GET requests only and compares the same conversation/job
with the saved baseline. Run it after a separately approved persistence test to
prove history survived that event. Merely running write mode does **not** establish
container-replacement persistence. This tool does not restart services or delete
its synthetic records. Conversation metadata lookup uses the API's recent-500
list limit; the rehearsal account should be quiet during the check.

## Safe local checks and consolidated integration plan

From Windows PowerShell, without contacting the running stack:

```powershell
# Set this to the installed Git Bash executable; paths with spaces are supported.
$env:GIT_BASH_PATH = "D:\Git\bin\bash.exe"
Get-ChildItem deploy/scripts/*.sh | ForEach-Object {
    & $env:GIT_BASH_PATH -n $_.FullName
    if ($LASTEXITCODE -ne 0) { throw 'Bash syntax check failed' }
}
# The deployment unit tests use this same GIT_BASH_PATH setting.
python -m unittest discover -s deploy/tests -v
python deploy/scripts/smoke.py --plan
python deploy/scripts/monitor.py --plan
```

When `GIT_BASH_PATH` is unset, the unit tests first locate `git.exe` on `PATH`
and find `bin\bash.exe` or `usr\bin\bash.exe` in that Git installation. They
then check `Git\bin\bash.exe` under `ProgramFiles` and `ProgramFiles(x86)`. They
do not search for a generic `bash.exe`, which could select WSL. If Git Bash is
not found, the tests report how to set `GIT_BASH_PATH`. Set that variable in the
same PowerShell session for both the syntax checks and unit tests when you need
to select a nonstandard installation. PowerShell passes paths containing spaces
as one argument. Bash discovery and validation run once in the outer test runner;
the fake Docker subprocesses do not repeat them or depend on the rewritten `PATH`.

Use the existing runbook's placeholder environment for `docker stack config`.
Unit tests use temporary files, a fake Docker CLI and a mock API on an ephemeral
loopback port; they never use the local validation stack or its credentials.

## Read-only monitoring

Run `monitor.py` on the Swarm manager with Docker CLI access. It performs one
point-in-time check: GET `/health` to verify API availability and the existing
API-to-PostgreSQL `SELECT 1` probe; read the `api`, `worker`, `db`, and `setup`
replica counts; and verify the configured number of Swarm nodes are Ready and
Active. Set `--expected-nodes 1` for a single-node local validation or
`--expected-nodes 2` for the two-Droplet deployment. It expects the configured
API/worker counts, one DB replica, and setup at zero.

For every running API, worker, and PostgreSQL replica, it separately checks the
Swarm task state, the container process state, and the container health status.
It inspects containers on the manager locally and uses the preverified
`WORKER_SSH` target with strict host-key checking for tasks on the other node.
All three services must have a Docker health check configured and report
`healthy`. The command issues only health/API reads and Docker inspection/list
commands; it does not update services, write database records, or create chat
jobs. For a remote operator, use an SSH tunnel and a loopback URL; no Basic
credentials are needed because the monitor uses the public health endpoint.

```bash
python3 deploy/scripts/monitor.py --plan
python3 deploy/scripts/monitor.py --stack agenthub --expected-nodes 2 --url http://127.0.0.1:18000
# On a single-node local validation stack, use --expected-nodes 1.
```

For scheduled service checks, host metrics and Volume alerts, use the [cloud operations runbook](CLOUD_OPERATIONS.md#monitor-both-droplets).

After review, run **one isolated rehearsal** on two native Linux VMs/Droplets,
using a new stack name, dedicated secrets, unused API port and a fresh mounted
test filesystem. Provisioning still requires a separate decision.

1. Run offline checks, then exercise preflight failures: missing variable/secret,
   missing or duplicate DB label, missing/wrong/read-only mount, wrong worker SSH
   target, missing cached image, wrong architecture, unavailable registry and
   port/data-path conflict. Confirm no deployment mutation occurs on failure.
2. Exercise the main-push release in the isolated rehearsal repository/environment. Verify every gate, GHCR
   permission, digest summary, and pulling the exact image on both nodes. Configure
   those digests and inspect the plan and read-only preflight.
3. Apply to the isolated stack. Record one healthy DB, exactly one new successful
   setup task, setup returned to zero and API/worker at 2/2. Confirm each node's
   health/placement and that port 5432 is not externally reachable.
4. Run smoke write/verify through the SSH tunnel. Save the receipt outside Git.
   Repeat the approved DB-task replacement, idle-worker failure and API-distribution
   checks from M1, using this rehearsal stack only. Compare the same saved history
   after recovery. Do not claim interrupted-job recovery without a separate test.
5. Reapply a compatible application release while retaining database image, mount
   and secret. Observe planned downtime and migration serialization. In this
   disposable rehearsal, test a second concurrent invocation, failed setup and
   timeout; prove there is no application start or blind migration retry on failure.
   Confirm a historical successful task cannot mask a new failed one.
6. With separate approval, reboot the DB host to validate the actual mount dependency
   and persistence; script preflight alone cannot establish reboot safety. Record
   timings, commands and limitations. Keep cleanup explicitly separate from tests.

## Known limitations and course review

Outstanding acceptance evidence includes a successful [independent restore drill](CLOUD_OPERATIONS.md#test-one-restore-in-isolation),
public certificate issuance and renewal with authenticated SSE through the deployed hostname,
and an automatic PR-authorized deploy and independently approved application-only rollback on a two-node rehearsal stack.
The offline delivery tests simulate GitHub reviews and Swarm tasks. The local
Caddy test verifies the redirect, a locally issued certificate and SSE event arrival.

One manager is not a control-plane quorum; one pinned DB and its Volume are not
database HA. Swarm cannot reschedule that DB safely to an unlabeled/empty node.
Caddy on the manager is a single ingress point. Operators provision infrastructure, configure alerts, rehearse recovery and review migration compatibility. The monitor checks availability. The authenticated smoke job checks processing. CI builds linux/amd64.
The automation intentionally does not change existing DB images, storage paths,
DB/user names or database secrets; those changes need a separate procedure.

Confirm lecture/rubric expectations for manager availability, external versus
Swarm load balancing, recovery evidence, monitoring, backups and what qualifies
as CD before claiming the full course requirements are met. The proposal still
uses Docker Swarm; this milestone introduces no Kubernetes. Docker documents the
[legacy Compose v3 stack deployment path](https://docs.docker.com/engine/swarm/stack-deploy/)
used by the existing stack.
