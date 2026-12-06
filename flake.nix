{
  description = "macOS global hotkey voice input powered by doubaoime-asr (isolated Nix flake)";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
  };

  outputs = { self, nixpkgs }:
    let
      darwinSystems = [ "aarch64-darwin" "x86_64-darwin" ];
      forAllSystems = f: nixpkgs.lib.genAttrs darwinSystems (system: f system);

      mkPackage = pkgs:
        let
          py = pkgs.python312;
          pyPkgs = py.pkgs;
          # 优先使用与 python protobuf 匹配的 protoc，避免生成代码与运行时版本不一致
          protocPkg = pyPkgs.protobuf.passthru.protobuf or pkgs.protobuf;
        in
        pyPkgs.buildPythonApplication {
          pname = "doubao-voice-mac";
          version = "0.1.0";
          pyproject = true;
          src = self;

          nativeBuildInputs = [
            protocPkg
            pkgs.makeWrapper
          ];

          build-system = [
            pyPkgs.setuptools
          ];

          dependencies = [
            pyPkgs.numpy
            pyPkgs.protobuf
            pyPkgs.pydantic
            pyPkgs.pyobjc-core
            pyPkgs.pyobjc-framework-Cocoa
            pyPkgs.pyobjc-framework-Quartz
            pyPkgs.requests
            pyPkgs.sounddevice
            pyPkgs.websockets
          ];

          # 放宽 setuptools 的版本字符串检查，并用当前 nixpkgs 的 protoc 重新生成 asr_pb2.py
          dontCheckRuntimeDeps = true;
          doCheck = false;

          preBuild = ''
            protoc -I doubao_voice/asr \
              --python_out=doubao_voice/asr \
              doubao_voice/asr/asr.proto
          '';

          # 将 libopus / portaudio 路径封装进可执行文件，实现零全局依赖
          makeWrapperArgs = [
            "--set" "LIBOPUS_PATH" "${pkgs.libopus}/lib/libopus.dylib"
            "--prefix" "DYLD_FALLBACK_LIBRARY_PATH" ":" "${pkgs.libopus}/lib:${pkgs.portaudio}/lib"
          ];

          meta = with pkgs.lib; {
            description = "macOS global hotkey voice input powered by doubaoime-asr";
            platforms = platforms.darwin;
            mainProgram = "doubao-voice";
          };
        };

      mkModule = isHomeManager:
        { config, lib, pkgs, ... }:
        let
          cfg = config.services.doubao-voice;
          defaultPkg = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
          args =
            [
              "${cfg.package}/bin/doubao-voice"
              "--provider" cfg.provider
              "--hotkey" cfg.hotkey
              "--mic" cfg.mic
              "--hud-style" cfg.hudStyle
              "--restore-delay" (toString cfg.restoreDelay)
              "--min-hold-ms" (toString cfg.minHoldMs)
            ]
            ++ lib.optionals (cfg.volcConfigFile != null) [ "--volc-config" cfg.volcConfigFile ]
            ++ lib.optionals (cfg.volcResourceId != null) [ "--volc-resource-id" cfg.volcResourceId ]
            ++ lib.optionals (cfg.credentialsPath != null) [ "--credentials" cfg.credentialsPath ]
            ++ lib.optionals (!cfg.enablePunctuation) [ "--no-punctuation" ]
            ++ lib.optionals (!cfg.enableItn) [ "--no-itn" ]
            ++ lib.optionals (!cfg.enableDdc) [ "--no-ddc" ]
            ++ lib.optionals (!cfg.enableSound) [ "--no-sound" ]
            ++ lib.optionals (!cfg.restoreClipboard) [ "--no-restore-clipboard" ]
            ++ lib.optionals cfg.useProxy [ "--use-proxy" ]
            ++ cfg.extraArgs;

          agentConfig = {
            ProgramArguments = args;
            RunAtLoad = true;
            KeepAlive = true;
            ProcessType = "Interactive";
            StandardOutPath = cfg.logPath;
            StandardErrorPath = cfg.logPath;
          };
        in
        {
          options.services.doubao-voice = {
            enable = lib.mkEnableOption "doubao-voice macOS global hotkey voice input";

            package = lib.mkOption {
              type = lib.types.package;
              default = defaultPkg;
              description = "The doubao-voice-mac package to run.";
            };

            provider = lib.mkOption {
              type = lib.types.enum [ "volcengine" "doubaoime" ];
              default = "volcengine";
              description = "ASR backend provider.";
            };

            volcConfigFile = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              description = "Path to local Volcengine credentials JSON file (kept outside /nix/store, e.g. ~/.config/doubao-voice-mac/volc.json or sops/agenix secret path).";
            };

            volcResourceId = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              description = "Volcengine X-Api-Resource-Id (defaults to volc.seedasr.sauc.duration for Doubao 2.0).";
            };

            hudStyle = lib.mkOption {
              type = lib.types.enum [ "auto" "glass-clear" "glass-regular" "frosted" "none" ];
              default = "auto";
              description = "Floating preview pill material style (auto follows macOS global NSGlassTintAmount and Reduce Transparency).";
            };

            mic = lib.mkOption {
              type = lib.types.str;
              default = "builtin";
              description = "Microphone selector: 'builtin' (lock to Mac built-in mic, never switch AirPods to HFP), 'default', or device name substring.";
            };

            hotkey = lib.mkOption {
              type = lib.types.enum [
                "globe"
                "fn"
                "right_option"
                "left_option"
                "right_command"
                "right_shift"
                "right_control"
                "f5"
                "f6"
                "f18"
                "f19"
              ];
              default = "globe";
              description = "Push-to-Talk global hotkey.";
            };

            credentialsPath = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              description = "Path to cache virtual device credentials (defaults to ~/.config/doubao-voice-mac/credentials.json).";
            };

            enablePunctuation = lib.mkOption {
              type = lib.types.bool;
              default = true;
              description = "Enable automatic punctuation.";
            };

            enableItn = lib.mkOption {
              type = lib.types.bool;
              default = true;
              description = "Enable Inverse Text Normalization (numbers/dates) for Volcengine ASR.";
            };

            enableDdc = lib.mkOption {
              type = lib.types.bool;
              default = true;
              description = "Enable semantic smoothing / disfluency removal for Volcengine ASR.";
            };

            enableSound = lib.mkOption {
              type = lib.types.bool;
              default = true;
              description = "Play subtle start/stop system sounds.";
            };

            restoreClipboard = lib.mkOption {
              type = lib.types.bool;
              default = true;
              description = "Restore previous clipboard contents after auto-pasting.";
            };

            useProxy = lib.mkOption {
              type = lib.types.bool;
              default = false;
              description = "Use system/environment proxy when connecting to Doubao ASR (disabled by default for direct low-latency connection).";
            };

            restoreDelay = lib.mkOption {
              type = lib.types.float;
              default = 0.40;
              description = "Seconds to wait after Cmd+V before restoring clipboard.";
            };

            minHoldMs = lib.mkOption {
              type = lib.types.int;
              default = 180;
              description = "Minimum hold duration in milliseconds when no speech is detected.";
            };

            logPath = lib.mkOption {
              type = lib.types.str;
              default = "/tmp/doubao-voice.log";
              description = "Path for stdout/stderr logs.";
            };

            extraArgs = lib.mkOption {
              type = lib.types.listOf lib.types.str;
              default = [ ];
              description = "Extra CLI arguments passed to doubao-voice.";
            };
          };

          config = lib.mkIf cfg.enable (
            if isHomeManager then {
              launchd.agents.doubao-voice = {
                enable = true;
                config = agentConfig;
              };
            } else {
              launchd.user.agents.doubao-voice = {
                serviceConfig = agentConfig;
              };
            }
          );
        };
    in
    {
      packages = forAllSystems (system:
        let
          pkgs = import nixpkgs { inherit system; };
        in
        {
          default = mkPackage pkgs;
          doubao-voice = mkPackage pkgs;
        }
      );

      apps = forAllSystems (system: {
        default = {
          type = "app";
          program = "${self.packages.${system}.default}/bin/doubao-voice";
        };
      });

      devShells = forAllSystems (system:
        let
          pkgs = import nixpkgs { inherit system; };
          pyEnv = pkgs.python312.withPackages (ps: [
            ps.numpy
            ps.protobuf
            ps.pydantic
            ps.pyobjc-core
            ps.pyobjc-framework-Cocoa
            ps.pyobjc-framework-Quartz
            ps.requests
            ps.sounddevice
            ps.websockets
          ]);
        in
        {
          default = pkgs.mkShell {
            packages = [
              pyEnv
              pkgs.libopus
              pkgs.portaudio
              pkgs.protobuf
            ];
            LIBOPUS_PATH = "${pkgs.libopus}/lib/libopus.dylib";
            DYLD_FALLBACK_LIBRARY_PATH = "${pkgs.libopus}/lib:${pkgs.portaudio}/lib";
            PYTHONPATH = ".";
          };
        }
      );

      darwinModules.default = mkModule false;
      homeManagerModules.default = mkModule true;
    };
}
