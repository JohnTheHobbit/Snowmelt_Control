# Snowmelt Control: MCP server for AI agents

This is a stdio MCP server, built on the official MCP Python SDK, that wraps the controller's REST API. Run it on the agent host (Paperclip), not on the Pi. It needs Python 3.10 or newer and the `mcp` package (`mcp>=1.10,<2`, see `requirements.txt`).

The tools an agent sees depend on its token's role. The server calls `GET /api/v1/whoami` and lists only the tools that role allows.

| File | Purpose |
|---|---|
| `snowmelt_mcp.py` | Entry point. MCP SDK server over stdio |
| `snowmelt_tools.py` | Tool table, REST client and role filtering (stdlib only) |
| `requirements.txt` | Python dependencies for the agent host |
| `SKILL.md` | Agent playbook |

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
- [ ] Copy the whole `agent_mcp/` folder to the Paperclip host, for example to `~/snowmelt_control/agent_mcp/`. The two `.py` files must stay together.
- [ ] Install the SDK into a venv there (skip if done):
  ```bash
  python3 -m venv ~/snowmelt_control/venv
  ~/snowmelt_control/venv/bin/pip install -r ~/snowmelt_control/agent_mcp/requirements.txt
  ```
- [ ] Run the tests with that venv. The SDK tests only run where `mcp` is installed:
  ```bash
  cd ~/snowmelt_control/tests   # copy tests/test_mcp.py here alongside agent_mcp/
  ~/snowmelt_control/venv/bin/python -m unittest test_mcp -v
  ```
- [ ] Register the MCP server for each agent, with that agent's token:
  ```json
  {
    "mcpServers": {
      "snowmelt": {
        "command": "/home/<user>/snowmelt_control/venv/bin/python",
        "args": ["/home/<user>/snowmelt_control/agent_mcp/snowmelt_mcp.py"],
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
  SNOWMELT_API_URL=... SNOWMELT_TOKEN=... npx @modelcontextprotocol/inspector ~/snowmelt_control/venv/bin/python snowmelt_mcp.py
  ```

## Environment

| Variable | Required | Purpose |
|---|---|---|
| `SNOWMELT_API_URL` | yes | Base URL of the Pi API, e.g. `http://192.168.1.x:8088` |
| `SNOWMELT_TOKEN` | yes | Bearer token from `make_token.py` |
| `SNOWMELT_CA_FILE` | no | CA bundle, when the API uses TLS (`api.tls_cert` / `api.tls_key`) |
| `SNOWMELT_TIMEOUT` | no | HTTP timeout in seconds (default 10) |
| `SNOWMELT_LOG_LEVEL` | no | Log level on stderr (default `WARNING`) |

## Notes

- **Use absolute paths in the MCP config.** Most MCP hosts do not expand `~`.
- **Role discovery retries.** If the Pi was unreachable when the agent started, the server lists only read tools, plus a `connection_status` tool. Once `whoami` succeeds, the server sends `notifications/tools/list_changed` and the full tool set appears.
- **Arguments are validated twice.** The SDK checks them against each tool's JSON Schema, and the Pi API enforces the hard limits again.
- **Logs go to stderr**, because stdout carries the protocol. Set `SNOWMELT_LOG_LEVEL=DEBUG` for more detail.
- **Writes are audited on the Pi** with the token name. Review them with the `get_audit` tool or `GET /api/v1/audit`.
- **The touchscreen "Agent Control" button is a kill switch.** When it is off, every write returns HTTP 423.
