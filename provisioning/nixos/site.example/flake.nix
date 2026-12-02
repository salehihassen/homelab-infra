{
  # Placeholder site for NixOS nodes. The real one lives in the untracked
  # local/nixos-site/ (copy this directory there) and replaces this input:
  #   --override-input site path:./local/nixos-site
  # The provisioning justfile passes that flag for you.
  description = "Private K3s node site settings (example)";

  # The real site adds the shared Home Manager modules, pinned in its own
  # flake.lock (nodes without it get no Home Manager profile):
  #   inputs.my-nixos-setup.url = "github:<owner>/my-nixos-setup";

  outputs = _: {
    # Root SSH keys baked into `just iso`, the installer USB image.
    installer.authorizedKeys = [ "ssh-ed25519 replace-with-public-key admin@example" ];

    hosts.example-node = {
      system = "x86_64-linux";
      module = {
        networking.hostName = "example-node";
        time.timeZone = "UTC";
        homelab.node = {
          adminUser = "admin";
          adminAuthorizedKeys = [ "ssh-ed25519 replace-with-public-key admin@example" ];
          storage.disk = "/dev/disk/by-id/replace-with-disk-id";
          unlock.tang.url = "http://tang.private.example";
        };
        # Generated during install by `just install`; keep it beside this file.
        # hardware.facter.reportPath = ./example-node.facter.json;
        # Join the cluster as another etcd server; needs a fixed LAN address
        # (a DHCP reservation) and local/secrets/<alias>/k3s-token.
        homelab.k3s = {
          enable = true;
          nodeIp = "192.0.2.11";
          serverAddr = "https://192.0.2.10:6443";
          tlsSan = [ "example-node.tailnet.example" ];
        };
      };
    };

    # Ubuntu hosts that run K3s. Only the homelab.k3s options apply; Ansible
    # installs the result (`just k3s-vars`, then `just apply`).
    ubuntuHosts.example-ubuntu-server = {
      system = "x86_64-linux";
      module = {
        homelab.k3s = {
          enable = true;
          nodeIp = "192.0.2.10";
          tlsSan = [ "example-ubuntu-server.tailnet.example" ];
          # Embedded etcd, so other servers can join. On a running SQLite
          # server this migrates its data in place.
          clusterInit = true;
          # A host that also runs Compose: reserve its share of memory, since
          # the scheduler can't see Docker's containers.
          settings.kubelet-arg = [
            "system-reserved=memory=4Gi"
            "kube-reserved=memory=512Mi"
          ];
        };
      };
    };
  };
}
