{
  config,
  lib,
  pkgs,
  ...
}:

# K3s settings shared by every private-cluster node, whatever its OS. NixOS
# nodes pass the result to services.k3s (nixos/modules/k3s.nix); Ubuntu nodes
# get the same package and config.yaml through Ansible (roles/k3s), from
# `nix eval` of the flake's ubuntuHosts output. Per-host values come from the
# untracked site flake.
let
  cfg = config.homelab.k3s;
  settingsFormat = pkgs.formats.yaml { };
in
{
  options.homelab.k3s = {
    enable = lib.mkEnableOption "K3s on this node";

    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.k3s_1_37;
      defaultText = lib.literalExpression "pkgs.k3s_1_37";
      description = "K3s release. Every node in the cluster must use the same one.";
    };

    role = lib.mkOption {
      type = lib.types.enum [
        "server"
        "agent"
      ];
      default = "server";
      description = "Servers also run workloads; agents only run workloads.";
    };

    clusterInit = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = ''
        Start embedded etcd on this server. Leave it off for the single
        SQLite server; turning it on later migrates SQLite to etcd.
      '';
    };

    serverAddr = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "https://server-1.private.example:6443";
      description = "Existing server to join. Null for the first server.";
    };

    tokenFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = ''
        File on the node holding the cluster token, for joining nodes. The
        first server generates its own under /var/lib/rancher/k3s/server/token.
      '';
    };

    nodeIp = lib.mkOption {
      type = lib.types.str;
      description = "LAN address the node uses for cluster traffic.";
    };

    tlsSan = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Extra API server names, such as the node's Tailscale name and address.";
    };

    settings = lib.mkOption {
      type = settingsFormat.type;
      default = { };
      description = "Extra config.yaml settings, merged over the defaults below.";
    };

    configFile = lib.mkOption {
      type = lib.types.path;
      readOnly = true;
      description = "Generated config.yaml.";
    };

    ansibleVars = lib.mkOption {
      type = lib.types.attrs;
      readOnly = true;
      description = "What roles/k3s needs to run this node on a non-NixOS host.";
    };
  };

  config = lib.mkIf cfg.enable {
    homelab.k3s.settings = {
      node-ip = lib.mkDefault cfg.nodeIp;
      tls-san = lib.mkDefault cfg.tlsSan;
      # Private cluster ranges: the K3s defaults, clear of the Docker
      # networks, the LAN, Tailscale and the public-edge cluster.
      cluster-cidr = lib.mkDefault "10.42.0.0/16";
      service-cidr = lib.mkDefault "10.43.0.0/16";
      cluster-dns = lib.mkDefault "10.43.0.10";
      # Host Caddy keeps 80/443; Services stay ClusterIP. nixpkgs' K3s embeds
      # only Traefik's charts, so the Gateway API CRD chart can't install.
      disable = lib.mkDefault [
        "traefik"
        "servicelb"
        "gateway-api-crd"
      ];
      flannel-backend = lib.mkDefault "vxlan";
      secrets-encryption = lib.mkDefault true;
      write-kubeconfig-mode = lib.mkDefault "0600";
    }
    // lib.optionalAttrs cfg.clusterInit { cluster-init = true; }
    // lib.optionalAttrs (cfg.serverAddr != null) { server = cfg.serverAddr; }
    // lib.optionalAttrs (cfg.tokenFile != null) { token-file = cfg.tokenFile; };

    homelab.k3s.configFile = settingsFormat.generate "k3s-config.yaml" cfg.settings;

    homelab.k3s.ansibleVars = {
      k3s_package = "${cfg.package}";
      k3s_role = cfg.role;
      k3s_config = cfg.settings;
    };

    assertions = [
      {
        assertion = lib.all (c: lib.elem c (cfg.settings.disable or [ ])) [
          "traefik"
          "servicelb"
        ];
        message = "homelab.k3s: keep Traefik and ServiceLB disabled so Caddy keeps 80/443.";
      }
      {
        assertion = (cfg.settings.secrets-encryption or false) == true;
        message = "homelab.k3s: encrypt Secrets at rest.";
      }
      {
        assertion = !(cfg.settings.disable-network-policy or false);
        message = "homelab.k3s: keep NetworkPolicy enforcement.";
      }
    ];
  };
}
