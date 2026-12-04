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

The dedicated host (`securitydedi`, [`dedicated/`](./dedicated)) runs the production, staging and support guests as [cloud-hypervisor](https://www.cloudhypervisor.org/) VMs on ZFS volumes.
Guest names, addresses, sizes and disks are all in [`dedicated/topology.nix`](./dedicated/topology.nix).
The host itself only runs the VMs, the network, and the agents that ship its metrics and logs to the support guest.

- Guests are ordinary NixOS machines that boot from their own disk ([`dedicated/guests/`](./dedicated/guests)).
  Deploy them directly with `nixos-rebuild --target-host`, the same way as before; deploying the host doesn't restart them.
  A changed hypervisor command line or firmware only takes effect on `systemctl restart vm-<name>` on the host.
  Build them with `nix-build -A dedicated.<host|production|staging|support>.config.system.build.toplevel` from the repository root.
- IPv6: each guest has a public address in `2a01:4f9:3b:220e:1::/80`.
- IPv4: the host's address is shared.
  The host relays HTTPS by SNI (TLS terminates in the guests) and HTTP by `Host` header.
- SSH: over IPv4, port 22 goes to production, `2200 + <guest id>` to each guest, and 2200 to the host itself.
  Over IPv6, port 22 reaches every machine on its own address; the guests also listen on their `2200 + <guest id>` port, so `ssh -p 2211 tracker-staging.security.nixos.org` works either way.
- Serial console, from the host: `socat -,raw,echo=0,escape=0x1d UNIX-CONNECT:/run/vm-<name>/serial.sock` (`Ctrl-]` to exit).
- Grafana on the support guest only listens locally: `ssh -L 3000:localhost:3000 -p 2212 root@65.21.200.158`.

Deploy the host and the support guest with [`deploy.sh`](./deploy.sh), from the repository root.
CI only deploys production and staging. Try changes to the host's network with `test` first: a reboot undoes it.

```bash
infra/deploy.sh test host
infra/deploy.sh switch support
```

### Adding a guest

1. Create its zvols on the host, with the sizes from `topology.nix`. They are thick-provisioned: the pool reserves their full size up front.

   ```bash
   zfs create -o canmount=off -o mountpoint=none -o primarycache=metadata zroot/vms  # once
   zfs create -V 30G -o volblocksize=16K zroot/vms/support
   ```

2. Build its installer and copy it to the host, then run it there.
   It refuses to touch a disk that isn't empty or a guest that is running.

   ```bash
   NIX_SSHOPTS="-p 2200" nix-copy-closure --to root@65.21.200.158 $(nix-build -A dedicated.install.support)
   ssh -p 2200 root@65.21.200.158 /nix/store/...-install-support/bin/install-support [--ssh-host-keys DIR]
   ```

   It leaves the guest's filesystems mounted under `/mnt/vm-<name>`, so you can copy in state before the first boot.
   Unmount them with `umount -R /mnt/vm-<name>` when done.

3. Set `enable = true` for the guest in `topology.nix` and deploy the host, which starts the VM and routes its traffic.
   If it has metrics, deploy the support guest too, so it scrapes the guest instead of its old address.

### Moving a tracker from Hetzner Cloud

Staging first, then production. The guests keep the cloud VMs' `stateVersion`, so they run the same Postgres major version and the data directory can be copied as is.

1. Copy the cloud VM's `/etc/ssh/ssh_host_*` to a private directory on the host.
   The secrets are encrypted to these keys, and `host_keys` lists them.
2. Install the guest as above with `--ssh-host-keys <that directory>`, but don't enable it yet.
3. Copy the database while the cloud VM keeps running, from the host (with your SSH agent forwarded):

   ```bash
   rsync -aH --numeric-ids --delete root@tracker-staging.security.nixos.org:/var/lib/postgresql/ /mnt/vm-staging/var/lib/postgresql/
   ```

4. On the cloud VM, `systemctl stop nix-security-tracker.target postgresql.service`, run the same `rsync` again, then `poweroff`.
   Don't delete the VM until the guest works.
5. `umount -R /mnt/vm-staging`, enable the guest and deploy the host and the support guest.
6. Point DNS at the dedicated host: the A record to the host's IPv4 address, the AAAA record to the guest's IPv6 address.
7. Certificates: once DNS has moved, restart the guest's `acme-*` unit for its domain so it gets a certificate instead of the self-signed placeholder.
8. Update the targets on prometheus.nixos.org: the exporters are only reachable over IPv6 now.

The guest rebuilds the rest of `/var/lib/nix-security-tracker` (the Nixpkgs checkout, the CVE cache, static files) by itself.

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
