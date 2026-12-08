# Nixpkgs security tracker infrastructure

This directory contains the infrastructure configuration for the Nixpkgs security tracker.
This includes both the NixOS configuration as well as the Terraform/OpenTofu files to spin up the resources.

## Hetzner Cloud

The infrastructure currently resides in [Hetzner Cloud](https://www.hetzner.com/cloud/), under the `nixpkgs-security-tracker` project.
To request access to the project on Hetzner Cloud, contact the [NixOS infrastructure team](https://nixos.org/community/teams/infrastructure/).
Besides the infrastructure team, @erethon also has access, but can't add users to the project.

## Terraform/OpenTofu

OpenTofu is used to spin up the VM infrastructure.
Its state is stored in Hetzner's Object Storage service.

Running `nix-shell` in this directory will drop you in a shell with OpenTofu available.
To quickly get information on the committed state run `tofu show`.
For more instructions on how to use OpenTofu refer to the [upstream documentation](https://opentofu.org/docs/).

## NixOS hosts

Since Hetzner Cloud doesn't support NixOS out of the box, the VM was initially spawned as a Debian host and then it was converted to NixOS as per the [provisioning NixOS via SSH tutorial](https://nix.dev/tutorials/nixos/provisioning-remote-machines).
If in the future we need to create more VMs and do it in a declarative way, we can use [nixos-anywhere](https://github.com/nix-community/nixos-anywhere).

## Dedicated host

In the near future, the [dedicated host](./dedicated) will run the production, staging and support guests as [cloud-hypervisor](https://www.cloudhypervisor.org/) VMs on ZFS volumes.
Guest names, addresses, sizes and disks are all in [`dedicated/topology.nix`](./dedicated/topology.nix).

- host: Runs only the VMs, network and vmagent/vlagent to ship metrics and logs to the support guest.
  - VMs: cloud hypervisor units (`vm-<name>.service`, these don't restart automatically when changed)
  - nginx: relay https by SNI, http by `Host` header to the guests.
  - vlagent/vmagent: ship local metrics and logs to the support guest.
  - ipv4 nat
  - ssh port forwarding: 22 to production, 2200 to the host, 2210 to production, 2211 to staging, 2212 to support.
  - ipv6 routing: each guest has a public address in `2a01:4f9:3b:220e:1::/80`. They also listen to the same SSH port as on the host.

- Guests: ordinary NixOS machines, boot from their own disk (zfs volume on the host).
  - support: runs victoriametrics, victorialogs, grafana.
    Grafana on the support guest only listens locally: `ssh -L 3000:localhost:3000 -p 2212 root@65.21.200.158`.
  - staging
  - production: separate volume for postgres data that can be snapshotted on the host.

All machines can be built with `nix-build -A systems.dedicated-<host|production|staging|support>` from ../default.nix and deployed with `infra/deploy.sh` from the repository root.

Serial console, from the host: `socat -,raw,echo=0,escape=0x1d UNIX-CONNECT:/run/vm-<name>/serial.sock` (`Ctrl-]` to exit).

CI deploys the support guest on every merge to `main`, and the host on every merge to `production`.
Try changes to the host's network with `test` before merging: a reboot undoes it.

```bash
infra/deploy.sh test host
infra/deploy.sh switch support
```

### Adding a guest

1. Create its zvols on the host, with the sizes from `topology.nix`.

   ```bash
   zfs create -o canmount=off -o mountpoint=none -o primarycache=metadata zroot/vms  # once
   zfs create -V 30G -o volblocksize=16K zroot/vms/support
   ```

2. Build its installer and copy it to the host, then run it there.
   It refuses to touch a disk that isn't empty or a guest that is running.

   ```bash
   NIX_SSHOPTS="-p 2200" nix-copy-closure --to root@65.21.200.158 $(nix-build -A dedicated-install.support)
   ssh -p 2200 root@65.21.200.158 /nix/store/...-install-support/bin/install-support [--ssh-host-keys DIR]
   ```

   It leaves the guest's filesystems mounted under `/mnt/vm-<name>`, so you can copy in state before the first boot.
   Unmount them with `umount -R /mnt/vm-<name>` when done.

3. Set `enable = true` for the guest in `topology.nix` and deploy the host, which starts the VM and routes its traffic.
   If it has metrics, deploy the support guest too, so it scrapes the guest instead of its old address.

## Deploying the security tracker

Deployments happen automatically via GitHub Actions. Whenever a merge happens on the `main` branch, a GitHub Action runs that updates the staging deployment of the tracker (tracker-staging.security.nixos.org).
Similarly, merges on the `production` branch get automatically applied to tracker.security.nixos.org.

## Adding SSH keys

To request access, open a pull request with:

- Your SSH public key added to a file `<your-github-handle>` in the [`keys`](./keys) directory
- In the respective environment ([staging](./staging.nix), [production](./production.nix), or [both](./common.nix)), an addition to:
  - `custom.dump-db.authorizedKeyFiles` for [obtaining a copy of the database](../CONTRIBUTING.md#resetting-the-database)
  - `users.users.root.openssh.authorizedKeys.keyFiles` for full access (only needed for operators, all development can be done locally)

## Secrets

Secrets are managed using [Agenix](https://github.com/ryantm/agenix).
Agenix decrypts secrets on the host by using its [OpenSSH host keys](https://github.com/ryantm/agenix#ageidentitypaths).
Reading the [Agenix tutorial](https://github.com/ryantm/agenix#tutorial) is recommended.

### Managing secrets

To add or edit a secret, you don't need to have access to the private keys.
You only have to make sure that the file for the secret you want to edit doesn't exist, (i.e. delete `secrets/name_of_secret.age` if it already exists) and then run `agenix -e secrets/name_of_secret.age` from the directory that `secrets.nix` is in.
Then commit `secrets/name_of_secret.age` as usual.

## Metrics

A [Prometheus Node Exporter](https://github.com/prometheus/node_exporter) exposes host specfic metrics.
These are scraped by [prometheus.nixos.org](https://prometheus.nixos.org/graph) and are also available under [grafana.nixos.org](https://grafana.nixos.org/d/rYdddlPWk/node-exporter-full?orgId=1&from=now-24h&to=now&timezone=browser&var-datasource=default&var-job=node&var-node=tracker.security.nixos.org:9100&var-diskdevices=%5Ba-z%5D%2B%7Cnvme%5B0-9%5D%2Bn%5B0-9%5D%2B%7Cmmcblk%5B0-9%5D%2B&refresh=1m).

Moreover, a [Postgres Exporter](https://github.com/prometheus-community/postgres_exporter) and a [SQL exporter](https://github.com/justwatchcom/sql_exporter) expose [application specific metrics](https://grafana.nixos.org/d/beo2uotj65lvkb/nix-security-tracker?orgId=1&from=now-6h&to=now&timezone=browser&var-Instance=tracker.security.nixos.org:9237).
Sources:

- [`sql_exporter-queries.nix`](./sql-exporter-queries.nix)
- [`application-metrics.nix`](./application-metrics.nix)
