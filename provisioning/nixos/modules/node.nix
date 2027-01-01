{
  config,
  lib,
  pkgs,
  inputs,
  ...
}:

# Base for every NixOS node in the private K3s cluster. Per-host values
# (hostname, admin user, keys, disk, Tang) come from the untracked site flake.
let
  cfg = config.homelab.node;
  dotfiles = inputs.site.inputs.my-nixos-setup or null;
in
{
  imports = [
    ./storage.nix
    ./unlock.nix
    ./k3s.nix
  ];

  options.homelab.node = {
    adminUser = lib.mkOption {
      type = lib.types.str;
      description = "Login user with sudo and the portable-core Home Manager profile.";
    };
    adminAuthorizedKeys = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      description = "SSH public keys for the admin user and initrd unlock.";
    };
    tailscaleAuthKeyFile = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/homelab-enroll/tailscale-auth.key";
      description = ''
        Single-use Tailscale auth key copied in at install time. tailscaled
        only reads it while the node isn't logged in.
      '';
    };
  };

  config = {
    system.stateVersion = "25.11";
    nixpkgs.hostPlatform = lib.mkDefault "x86_64-linux";

    boot.loader.systemd-boot = {
      enable = true;
      xbootldrMountPoint = "/boot";
      configurationLimit = 10;
    };
    boot.loader.efi = {
      efiSysMountPoint = "/efi";
      canTouchEfiVariables = true;
    };

    networking.useNetworkd = true;
    systemd.network.networks."10-ethernet" = {
      matchConfig.Type = "ether";
      networkConfig.DHCP = "yes";
    };
    networking.firewall.enable = true;

    services.openssh = {
      enable = true;
      settings = {
        PasswordAuthentication = false;
        KbdInteractiveAuthentication = false;
        PermitRootLogin = "no";
      };
    };

    users.users.${cfg.adminUser} = {
      isNormalUser = true;
      extraGroups = [ "wheel" ];
      openssh.authorizedKeys.keys = cfg.adminAuthorizedKeys;
    };
    # Key-only SSH with passwordless sudo, so `nixos-rebuild --target-host`
    # and Ansible-style automation need no password on the node.
    security.sudo.wheelNeedsPassword = false;
    security.sudo.execWheelOnly = true;
    nix.settings = {
      experimental-features = [
        "nix-command"
        "flakes"
      ];
      trusted-users = [ "@wheel" ];
    };
    nix.gc = {
      automatic = true;
      dates = "weekly";
      options = "--delete-older-than 30d";
    };

    services.tailscale = {
      enable = true;
      authKeyFile = cfg.tailscaleAuthKeyFile;
      openFirewall = true;
    };

    # A node that hangs reboots itself instead of waiting for someone at its
    # power button; its disk unlocks unattended (unlock.nix). systemd pets the
    # hardware watchdog, and a kernel lockup panics, then reboots after 10s
    # (the kubelet sets the same once K3s runs). The panic's log is kept in
    # EFI pstore and archived to /var/lib/systemd/pstore on the next boot.
    systemd.settings.Manager = {
      RuntimeWatchdogSec = "30s";
      RebootWatchdogSec = "10min";
    };
    # On server-4 (Intel NUC 11) systemd otherwise picks intel_oc_wdt, which
    # didn't reset a crashed node; iTCO_wdt is then the only watchdog.
    boot.blacklistedKernelModules = [ "intel_oc_wdt" ];
    boot.kernel.sysctl = {
      "kernel.panic" = 10;
      "kernel.softlockup_panic" = 1;
      "kernel.hardlockup_panic" = 1;
    };

    time.timeZone = lib.mkDefault "UTC";
    zramSwap.enable = true;
    services.fstrim.enable = true;
    services.smartd.enable = lib.mkDefault true;

    environment.systemPackages = with pkgs; [
      (callPackage ../agent-otel-package.nix { })
      clevis
      cryptsetup
      jose
      tpm2-tools
      xfsprogs
      smartmontools
      ethtool
      pciutils
      usbutils
    ];

    # portable-core from my-nixos-setup, which the site flake pins, with
    # dotfiles linked read-only from that input (see its README for editing).
    home-manager = lib.mkIf (dotfiles != null) {
      useGlobalPkgs = true;
      useUserPackages = true;
      extraSpecialArgs = {
        username = cfg.adminUser;
        dotfilesRoot = "/home/${cfg.adminUser}/.dotfiles-unused";
      };
      users.${cfg.adminUser} = {
        imports = [ dotfiles.homeModules.portable-core ];
        dotfiles.source = dotfiles;
      };
    };
  };
}
