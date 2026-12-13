{ config, lib, ... }:

# Runs the shared K3s settings (provisioning/k3s/module.nix) with the NixOS
# services.k3s module.
let
  cfg = config.homelab.k3s;
  ingress = cfg.ingress;
in
{
  imports = [ ../../k3s/module.nix ];

  options.homelab.k3s.ingress = {
    listenAddresses = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [
        "100.64.0.11"
        "fd7a:115c:a1e0::11"
      ];
      description = ''
        The node's Tailscale addresses. When set, port 443 on each forwards to
        the cluster's Gateway (kubernetes/infrastructure/gateway), and the node
        should carry the homelab.example/ingress=true label.
      '';
    };

    target = lib.mkOption {
      type = lib.types.str;
      default = "10.43.80.21:443";
      description = "The Envoy Service's ClusterIP and port (kubernetes/infrastructure/gateway/gateway.yaml).";
    };
  };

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

    # A plain TCP relay to the Caddy Service: TLS ends in Caddy, and Pods
    # need no host network or privileged port. FreeBind lets the socket
    # start before Tailscale has its addresses.
    systemd.sockets.homelab-ingress = lib.mkIf (ingress.listenAddresses != [ ]) {
      description = "HTTPS on the Tailscale addresses, for the cluster's Gateway";
      wantedBy = [ "sockets.target" ];
      listenStreams = map (
        address: if lib.hasInfix ":" address then "[${address}]:443" else "${address}:443"
      ) ingress.listenAddresses;
      socketConfig.FreeBind = true;
    };
    systemd.services.homelab-ingress = lib.mkIf (ingress.listenAddresses != [ ]) {
      description = "Relay HTTPS to the cluster's Gateway";
      requires = [ "homelab-ingress.socket" ];
      after = [ "homelab-ingress.socket" ];
      serviceConfig = {
        ExecStart = "${config.systemd.package}/lib/systemd/systemd-socket-proxyd --connections-max=1024 ${ingress.target}";
        DynamicUser = true;
        CapabilityBoundingSet = "";
        NoNewPrivileges = true;
        PrivateDevices = true;
        PrivateTmp = true;
        ProtectHome = true;
        ProtectSystem = "strict";
        RestrictAddressFamilies = [
          "AF_INET"
          "AF_INET6"
          "AF_UNIX"
        ];
      };
    };
    networking.firewall.interfaces.tailscale0.allowedTCPPorts = lib.mkIf (
      ingress.listenAddresses != [ ]
    ) [ 443 ];
  };
}
