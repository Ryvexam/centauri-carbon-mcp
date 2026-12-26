# centauri-carbon-mcp

An [MCP](https://modelcontextprotocol.io) server that lets an AI agent run an Elegoo Centauri Carbon over your local
network: slice a model, send it, check the plate on camera, start the print, follow it, adjust it, stop it. No cloud
account, no change to the printer's firmware.

It also includes a control panel with the live camera, for you rather than the agent.

> [!WARNING]
> This is an unofficial project, not affiliated with Elegoo. It drives a machine that heats to 300 °C and moves by
> itself. Do not leave a print unattended because an agent is watching it. `centauri_stop_print` is a normal stop, not
> an emergency stop: only the power switch is.

## Status

Developed on a Centauri Carbon 1 with firmware V1.4.49. The Centauri Carbon 2 is not supported.

| Checked on | What |
|---|---|
| Real printer | status, camera, light, fans, heating, homing, moves, upload, rename, delete |
| Simulator only | start, pause, resume, stop, print speed |

Slicing needs macOS with [ElegooSlicer](https://github.com/ELEGOO-3D/ElegooSlicer). The rest does not depend on macOS, but
Linux and Windows are untested.

## Install

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/).
2. Read the printer's IP address in the network settings on its screen. It must be on the same network as your computer.
3. Add the server to your client, with your printer's address instead of `192.168.1.50`.

Claude Code:

```bash
claude mcp add centauri --scope user --env CENTAURI_HOST=192.168.1.50 -- uvx --from git+https://github.com/Ryvexam/centauri-carbon-mcp centauri-carbon-mcp
```

Claude Desktop (Settings > Developer > Edit Config) and other MCP clients:

```json
{
  "mcpServers": {
    "centauri": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/Ryvexam/centauri-carbon-mcp", "centauri-carbon-mcp"],
      "env": { "CENTAURI_HOST": "192.168.1.50" }
    }
  }
}
```

If the client does not find `uvx`, give its full path, shown by `which uvx`. On macOS, allow the client under System
Settings > Privacy & Security > Local Network.

Then ask, for example: "Is my printer idle? Show me the plate." or "Slice bracket.stl in PETG, send it, and print it if
the plate is empty."

| Environment variable | Use |
|---|---|
| `CENTAURI_HOST` | IP address of the printer. Without it, the server looks for the printer on the network |
| `ELEGOO_SLICER_APP` | Path of ElegooSlicer, if not `/Applications/ElegooSlicer.app` |

## Tools

All names start with `centauri_`.

| | |
|---|---|
| See | `get_status`, `get_printer_info`, `snapshot`, `list_files`, `get_file_info`, `get_print_history`, `list_slicer_presets`, `open_panel` |
| Print | `slice_model`, `upload_file`, `start_print`, `pause_print`, `resume_print`, `stop_print` |
| Adjust | `set_temperature`, `set_fans`, `set_light`, `set_print_speed`, `home_axes`, `move_axis` |
| Files | `rename_file`, `delete_files` |

Filament loading, power and free G-code are not available.

## Safety rules

They are enforced by the server, whatever the agent asks:

- There is no raw command tool. An unknown command can crash the firmware and kill a running print, so only commands used
  by the printer's own web interface are sent.
- The nozzle is limited to 300 °C and the bed to 110 °C, in G-code files too.
- Moves, homing, uploads, renames and deletions are refused during a print.
- Starting a print needs an idle printer, a camera picture less than 10 minutes old, and the agent's statement that the
  plate is empty. The server cannot check that statement.
- G-code sliced for another printer is refused.
- Moves need homing first and stay inside the 256 mm volume.

## Panel and HTTP access

`centauri_open_panel` shows the panel inside clients that support MCP Apps. To use it in a browser, clone this
repository, run the HTTP server, then open the panel from a second terminal:

```bash
CENTAURI_HOST=192.168.1.50 uv run centauri-carbon-mcp --http
```

```bash
uv run centauri-carbon-mcp --open
```

The server listens on `127.0.0.1:8787` only. The panel is at `/`, the MCP endpoint at `/mcp`. Every call needs the header
`Authorization: Bearer <token>`, with the token created in `~/.config/centauri-carbon-mcp/token`. Whoever has it controls
the printer.

To reach it from your other devices, put a private HTTPS proxy in front, for example Tailscale:

```bash
uv run centauri-carbon-mcp --http --public-host <machine>.<tailnet>.ts.net
```

```bash
tailscale serve --bg 8787
```

Do not expose it to the internet.

## Firmware notes (V1.4.49)

Found on a real machine. They may help other projects:

- `Ack: 0` means received, not done. Every action here reads the status again and returns `confirmed`.
- The light command toggles the light, whatever value is sent.
- The rename command (257) moves the file but the listing keeps the old name, so the server copies, then deletes.
- After an upload the printer checks the file before listing it.
- Homing heats the nozzle to 140 °C and touches the plate. The printer can report itself as idle meanwhile, and it ends at
  Y 264.5, outside the print volume.
- The printer also pushes statuses nobody asked for: only the one that follows your request is current.
- The ElegooSlicer command line ignores preset inheritance and falls back to wrong defaults (bed at 45 °C instead of
  60 °C for PLA), so presets are flattened first.

## Development

```bash
git clone https://github.com/Ryvexam/centauri-carbon-mcp
cd centauri-carbon-mcp
uv run pytest -n auto
```

The tests need no printer: `tests/fake_printer.py` is a simulator that dies on any command or payload the real firmware
would not expect. Slicing tests are skipped without ElegooSlicer. To see the panel against the simulator (needs ffmpeg):

```bash
uv run python tests/demo.py printing
```

## Credits

The protocol was read from the printer's own web interface and from the
[protocol notes of pycentauri](https://github.com/bjan/pycentauri/blob/main/docs/PROTOCOL.md). pycentauri is a Python client,
command line and MCP server for the same printer: have a look at it too.

## License

[MIT](LICENSE)
