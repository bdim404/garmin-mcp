pkgs: { baseUrl, allowedLogin, port ? 8470, interval ? "*:0/5" }:
let
  python = pkgs.python3.withPackages (ps:
    let
      ua-generator = ps.buildPythonPackage rec {
        pname = "ua_generator";
        version = "2.1.7";
        format = "wheel";
        src = ps.fetchPypi {
          inherit pname version format;
          dist = "py3";
          python = "py3";
          hash = "sha256-ioDMqVaBiPp6Y+N2SwXzbGzP91sy+GJV1nz9KMWbTek=";
        };
        pythonImportsCheck = [ "ua_generator" ];
      };
    in [
      ps.fastmcp
      (ps.buildPythonPackage rec {
        pname = "garminconnect";
        version = "0.3.19";
        format = "wheel";
        src = ps.fetchPypi {
          inherit pname version format;
          dist = "py3";
          python = "py3";
          hash = "sha256-NHlAgEnzkZLo5HlgD76lyuO1e3PSaAdeL4zbgvhStq4=";
        };
        dependencies = [ ps.curl-cffi ps.requests ua-generator ];
        pythonRelaxDeps = [ "curl_cffi" "requests" ];
        pythonImportsCheck = [ "garminconnect" ];
      })
    ]);
  state = "/var/lib/garmin";
  env = ''
    Environment=GARMIN_DB=${state}/garmin.db
    Environment=GARMIN_TOKENS=${state}/garmin_tokens.json
  '';
  sync = pkgs.writeShellScriptBin "garmin-sync" ''
    export GARMIN_DB=''${GARMIN_DB:-${state}/garmin.db}
    export GARMIN_TOKENS=''${GARMIN_TOKENS:-${state}/garmin_tokens.json}
    mkdir -p ${state}
    exec ${python}/bin/python3 ${./garmin-sync.py} "$@"
  '';
in [
  sync
  (pkgs.writeTextFile {
    name = "garmin-sync-service";
    destination = "/etc/systemd/system/garmin-sync.service";
    text = ''
      [Unit]
      Description=Pull Garmin Connect data into the local cache
      After=network-online.target
      Wants=network-online.target
      ConditionPathExists=${state}/garmin_tokens.json

      [Service]
      Type=oneshot
      ${env}
      StateDirectory=garmin
      StateDirectoryMode=0700
      ExecStart=${python}/bin/python3 ${./garmin-sync.py}
      MemoryMax=256M
      TimeoutStartSec=10min
    '';
  })
  (pkgs.writeTextFile {
    name = "garmin-sync-timer";
    destination = "/etc/systemd/system/garmin-sync.timer";
    text = ''
      [Unit]
      Description=Pull Garmin Connect data on ${interval}

      [Timer]
      OnCalendar=${interval}
      RandomizedDelaySec=30s

      [Install]
      WantedBy=timers.target
    '';
  })
  (pkgs.writeTextFile {
    name = "garmin-mcp-service";
    destination = "/etc/systemd/system/garmin-mcp.service";
    text = ''
      [Unit]
      Description=Garmin MCP server and Grafana API
      After=network-online.target
      Wants=network-online.target
      ConditionPathExists=/etc/garmin/env

      [Service]
      ${env}
      Environment=GARMIN_BASE_URL=${baseUrl}
      Environment=GARMIN_ALLOWED_LOGIN=${allowedLogin}
      Environment=GARMIN_PORT=${toString port}
      Environment=FASTMCP_HOME=${state}/fastmcp
      Environment=FASTMCP_SHOW_SERVER_BANNER=false
      EnvironmentFile=/etc/garmin/env
      StateDirectory=garmin
      StateDirectoryMode=0700
      ExecStart=${python}/bin/python3 ${./garmin-mcp.py}
      MemoryMax=384M
      Restart=always
      RestartSec=5

      [Install]
      WantedBy=multi-user.target
    '';
  })
]
