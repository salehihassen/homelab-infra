{ config, lib, ... }:

# Runs the shared K3s settings (provisioning/k3s/module.nix) with the NixOS
# services.k3s module.
let
  cfg = config.homelab.k3s;
in
{
  imports = [ ../../k3s/module.nix ];

  config = lib.mkIf cfg.enable {
    services.k3s = {
      enable = true;
      inherit (cfg) package role;
      configPath = cfg.configFile;
    };

    # API, kubelet and Flannel VXLAN for the other nodes; etcd client and peer
    # ports when this server runs a member. Pod traffic uses the CNI interfaces.
    networking.firewall = {
      allowedTCPPorts = [
        6443
        10250
      ]
      ++ lib.optionals cfg.etcd [
        2379
        2380
      ];
      allowedUDPPorts = [ 8472 ];
      trustedInterfaces = [
        "cni0"
        "flannel.1"
      ];
    };

    # The node's networkd rule matches every Ethernet-type link, Pod veths
    # included, and would pull them off the cni0 bridge. Leave K3s's links
    # to K3s.
    systemd.network.networks."01-k3s-unmanaged" = lib.mkIf config.networking.useNetworkd {
      matchConfig.Name = "veth* cni* flannel*";
      linkConfig.Unmanaged = true;
    };
  };
}
