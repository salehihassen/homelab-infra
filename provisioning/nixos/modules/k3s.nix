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

    # API, kubelet and Flannel VXLAN for the other nodes; etcd only when this
    # server runs it. Pod traffic itself uses the CNI interfaces.
    networking.firewall = {
      allowedTCPPorts = [
        6443
        10250
      ]
      ++ lib.optionals cfg.clusterInit [
        2379
        2380
      ];
      allowedUDPPorts = [ 8472 ];
      trustedInterfaces = [
        "cni0"
        "flannel.1"
      ];
    };
  };
}
