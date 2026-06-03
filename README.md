# opencode-mcp-server

Python FastMCP server exposing remote workspace tools for OpenCode.

## Run

```bash
uv run python main.py --workdir D:\\Source\\ai_create\\opencode\\123
```

Default HTTP port is `8000`. To use another port:

```bash
uv run python main.py --workdir D:\\Source\\ai_create\\opencode\\123 --port 8765
```

Without `--workdir`, the server runs in stdio mode for local MCP development.

## Tools

Existing core tools:

- `read_file`
- `write_file`
- `list_directory`
- `execute_command`
- `grep_search`
- `glob_search`
- `get_file_info`
- `get_workdir`

New tools added for better remote development:

- `replace_text`: exact search/replace with dry-run support.
- `delete_path`: delete files/directories with dry-run and recursive control.
- `move_path`: move/rename files/directories with dry-run and overwrite control.
- `http_request`: make HTTP/HTTPS requests from the remote server.
- `git_status`: run `git status --short`.
- `git_diff`: run `git diff` or staged diff, optionally for one file.
- `run_diagnostics`: lightweight Python syntax diagnostics via `py_compile`.
- `start_background_command`: launch long-running shell commands without blocking.
- `background_command_status`: poll a background command.
- `background_command_output`: read background stdout/stderr logs incrementally.
- `stop_background_command`: terminate or kill a background command; on Windows it stops the process tree.

`execute_command` also accepts `timeout_seconds`, so blocking commands can be bounded.

All path-based tools resolve relative paths against the configured MCP working directory and reject paths outside it.
