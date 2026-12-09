# Snowmelt Control: MCP server for AI agents

This is a stdio MCP server that wraps the controller's REST API. It needs only Python 3.9+ and no other packages. Run it on the agent host (Paperclip), not on the Pi.

The tools an agent sees depend on its token's role. At startup the server calls `GET /api/v1/whoami` and registers only the tools that role allows.

## Setup checklist

- [ ] **On the Pi**, create one token per agent or role:
  ```bash
  cd /home/pi/snowmelt_control
  ./venv/bin/python scripts/make_token.py paperclip-observer observer
  ```
  Paste the printed YAML under `api.tokens` in `secrets.yaml`, then restart:
  ```bash
  sudo systemctl restart snowmelt.service
  ```
- [ ] **On the Paperclip host**, check that the API is reachable:
  ```bash
  curl http://<pi-host>:8088/api/v1/ping
  ```
- [ ] Copy `snowmelt_mcp.py` and `SKILL.md` to the Paperclip host.
- [ ] Register the MCP server for each agent, with that agent's token:
  ```json
  {
    "mcpServers": {
      "snowmelt": {
        "command": "python3",
        "args": ["/opt/agents/snowmelt/snowmelt_mcp.py"],
        "env": {
          "SNOWMELT_API_URL": "http://<pi-host>:8088",
          "SNOWMELT_TOKEN": "sm_..."
        }
      }
    }
  }
  ```
- [ ] Attach `SKILL.md` to the agent as a skill. It is the system primer and diagnosis playbook.
- [ ] Optional: test interactively:
  ```bash
  SNOWMELT_API_URL=... SNOWMELT_TOKEN=... npx @modelcontextprotocol/inspector python3 snowmelt_mcp.py
  ```

## Environment

| Variable | Required | Purpose |
|---|---|---|
| `SNOWMELT_API_URL` | yes | Base URL of the Pi API, e.g. `http://192.168.1.x:8088` |
| `SNOWMELT_TOKEN` | yes | Bearer token from `make_token.py` |
| `SNOWMELT_CA_FILE` | no | CA bundle, when the API uses TLS (`api.tls_cert` / `api.tls_key`) |
| `SNOWMELT_TIMEOUT` | no | HTTP timeout in seconds (default 10) |

## Notes

- **Role discovery retries.** If the Pi was unreachable when the agent started, the server lists only read tools, plus a `connection_status` tool. Full tools appear once `whoami` succeeds.
- **Writes are audited on the Pi** with the token name. Review them with the `get_audit` tool or `GET /api/v1/audit`.
- **The touchscreen "Agent Control" button is a kill switch.** When it is off, every write returns HTTP 423.
