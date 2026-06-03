import argparse
import asyncio
import base64
import fnmatch
import json
import os
import platform
import py_compile
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP


BACKGROUND_JOBS: dict[str, dict[str, Any]] = {}
BACKGROUND_COUNTER = 0


def _resolve_path(path: str, wd: Path) -> Path:
    candidate = Path(path or ".")
    if not candidate.is_absolute():
        candidate = wd / candidate
    return candidate.resolve()


def _require_inside(path: str, wd: Path) -> Path:
    resolved = _resolve_path(path, wd)
    try:
        resolved.relative_to(wd)
    except ValueError:
        raise PermissionError(
            f"Access denied: '{path}' resolves to '{resolved}' "
            f"which is outside the allowed working directory '{wd}'"
        )
    return resolved


def _require_dir(path: str, wd: Path) -> Path:
    resolved = _require_inside(path, wd)
    if not resolved.exists():
        raise FileNotFoundError(f"Path not found: {path}")
    if not resolved.is_dir():
        raise NotADirectoryError(f"Not a directory: {path}")
    return resolved


def _json(data: Any) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False)


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _read_text_slice(path: Path, offset: int, max_chars: int) -> tuple[str, int]:
    safe_offset = max(offset, 0)
    safe_max = max(max_chars, 0)
    with path.open("r", encoding="utf-8", errors="replace") as file:
        file.seek(safe_offset)
        text = file.read(safe_max)
        next_offset = file.tell()
    return text, next_offset


def _process_info(job_id: str, job: dict[str, Any]) -> dict[str, Any]:
    process: subprocess.Popen[str] = job["process"]
    return {
        "task_id": job_id,
        "label": job["label"],
        "command": job["command"],
        "pid": process.pid,
        "running": process.poll() is None,
        "exit_code": process.poll(),
        "cwd": job["cwd"],
        "started_at": job["started_at"],
        "stdout_path": job["stdout_path"],
        "stderr_path": job["stderr_path"],
    }


def _stop_process_tree(process: subprocess.Popen[str], force: bool) -> None:
    if process.poll() is not None:
        return

    if platform.system().lower() == "windows":
        command = ["taskkill", "/PID", str(process.pid), "/T"]
        if force:
            command.append("/F")
        subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    else:
        if force:
            process.kill()
        else:
            process.terminate()

    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def create_server(workdir: str, port: int = 0) -> FastMCP:
    wd = Path(workdir).resolve()
    server_port = port or int(os.environ.get("MCP_PORT", "8000"))

    mcp = FastMCP(
        "opencode-mcp-server",
        host="0.0.0.0",
        port=server_port,
        log_level="WARNING",
        stateless_http=True,
        json_response=True,
    )

    @mcp.tool()
    async def read_file(path: str, offset: int = 0, limit: int = -1) -> str:
        """Read lines from a file within the working directory.

        Args:
            path: Path relative to or inside the working directory.
            offset: Line number to start from (0-indexed, default 0).
            limit: Maximum number of lines to return (-1 for entire file).
        """
        try:
            filepath = _require_inside(path, wd)
            if not filepath.exists():
                return f"Error: file not found: {path}"
            if not filepath.is_file():
                return f"Error: not a file: {path}"
            content = filepath.read_text(encoding="utf-8", errors="replace")
            lines = content.splitlines(keepends=True)

            start = max(offset, 0)
            end = min(start + limit, len(lines)) if limit >= 0 else len(lines)
            selected = lines[start:end]

            result = []
            for i, line in enumerate(selected, start=start + 1):
                result.append(f"{i}: {line}")
            return "".join(result)
        except PermissionError as e:
            return f"Error: {e}"

    @mcp.tool()
    async def write_file(path: str, content: str) -> str:
        """Write content to a file within the working directory.
        Creates parent directories if they don't exist.

        Args:
            path: Path relative to or inside the working directory.
            content: Text content to write.
        """
        try:
            filepath = _require_inside(path, wd)
            filepath.parent.mkdir(parents=True, exist_ok=True)
            filepath.write_text(content, encoding="utf-8")
            return f"Written {len(content)} bytes to {filepath}"
        except PermissionError as e:
            return f"Error: {e}"

    @mcp.tool()
    async def replace_text(path: str, old: str, new: str, count: int = 0, dry_run: bool = True) -> str:
        """Replace exact text in a file without rewriting the whole file by hand.

        Args:
            path: File path relative to or inside the working directory.
            old: Exact text to search for.
            new: Replacement text.
            count: Maximum replacements; 0 means replace all matches.
            dry_run: Preview only when true. Set false to write changes.
        """
        if old == "":
            return "Error: old text must not be empty"
        try:
            filepath = _require_inside(path, wd)
            if not filepath.exists():
                return f"Error: file not found: {path}"
            if not filepath.is_file():
                return f"Error: not a file: {path}"
            content = filepath.read_text(encoding="utf-8", errors="replace")
            matches = content.count(old)
            if matches == 0:
                return "Error: old text not found"
            replacement_limit = count if count > 0 else matches
            updated = content.replace(old, new, replacement_limit)
            replacements = min(matches, replacement_limit)
            result = {
                "path": str(filepath.relative_to(wd)),
                "matches": matches,
                "replacements": replacements,
                "dry_run": dry_run,
            }
            if not dry_run:
                filepath.write_text(updated, encoding="utf-8")
                result["written"] = True
            return _json(result)
        except PermissionError as e:
            return f"Error: {e}"

    @mcp.tool()
    async def delete_path(path: str, recursive: bool = False, dry_run: bool = True) -> str:
        """Delete a file or directory inside the working directory.

        Args:
            path: Path to delete.
            recursive: Required for non-empty directories.
            dry_run: Preview only when true. Set false to delete.
        """
        try:
            target = _require_inside(path, wd)
            if not target.exists():
                return f"Error: path not found: {path}"
            if target == wd:
                return "Error: refusing to delete the working directory root"
            info = {
                "path": str(target.relative_to(wd)),
                "type": "directory" if target.is_dir() else "file",
                "dry_run": dry_run,
            }
            if dry_run:
                return _json(info)
            if target.is_dir():
                if recursive:
                    shutil.rmtree(target)
                else:
                    target.rmdir()
            else:
                target.unlink()
            info["deleted"] = True
            return _json(info)
        except (PermissionError, OSError) as e:
            return f"Error: {e}"

    @mcp.tool()
    async def move_path(source: str, destination: str, overwrite: bool = False, dry_run: bool = True) -> str:
        """Move or rename a file/directory inside the working directory.

        Args:
            source: Existing path to move.
            destination: Destination path inside the working directory.
            overwrite: Replace destination if it already exists.
            dry_run: Preview only when true. Set false to move.
        """
        try:
            src = _require_inside(source, wd)
            dst = _require_inside(destination, wd)
            if not src.exists():
                return f"Error: source not found: {source}"
            if src == wd:
                return "Error: refusing to move the working directory root"
            if dst.exists() and not overwrite:
                return f"Error: destination already exists: {destination}"
            result = {
                "source": str(src.relative_to(wd)),
                "destination": str(dst.relative_to(wd)),
                "overwrite": overwrite,
                "dry_run": dry_run,
            }
            if dry_run:
                return _json(result)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists() and overwrite:
                if dst.is_dir():
                    shutil.rmtree(dst)
                else:
                    dst.unlink()
            shutil.move(str(src), str(dst))
            result["moved"] = True
            return _json(result)
        except (PermissionError, OSError) as e:
            return f"Error: {e}"

    @mcp.tool()
    async def list_directory(path: str = ".") -> str:
        """List files and subdirectories within the working directory.

        Args:
            path: Directory path relative to or inside the working directory.
        """
        try:
            dirpath = _require_dir(path, wd)
            entries = []
            for entry in sorted(dirpath.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower())):
                is_dir = entry.is_dir()
                label = "dir " if is_dir else "file"
                size = entry.stat().st_size if not is_dir else 0
                rel = entry.relative_to(wd)
                entries.append(f"{label} {size:>12,}  {rel}")

            header = f"Listing: {dirpath}\n{'=' * 60}\n"
            return header + "\n".join(entries)
        except (PermissionError, FileNotFoundError, NotADirectoryError) as e:
            return f"Error: {e}"

    @mcp.tool()
    async def execute_command(command: str, workdir: str = "", timeout_seconds: int = 0) -> str:
        """Execute a shell command inside the working directory.

        WARNING: This tool executes arbitrary commands on the server.
        Use with caution.

        Args:
            command: Shell command to execute.
            workdir: Subdirectory within the working directory (empty = root).
            timeout_seconds: Kill command after this many seconds; 0 disables timeout.
        """
        try:
            cwd = _require_inside(workdir, wd) if workdir else wd
            if not cwd.exists() or not cwd.is_dir():
                return f"Error: working directory not found: {cwd}"
        except PermissionError as e:
            return f"Error: {e}"

        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(cwd),
            )
            try:
                if timeout_seconds > 0:
                    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
                else:
                    stdout, stderr = await proc.communicate()
            except asyncio.TimeoutError:
                proc.kill()
                stdout, stderr = await proc.communicate()
                return "\n".join(
                    part
                    for part in [
                        _decode(stdout).rstrip(),
                        f"[stderr]\n{_decode(stderr).rstrip()}" if stderr else "",
                        f"[timeout after {timeout_seconds}s]",
                    ]
                    if part
                )

            stdout_str = _decode(stdout)
            stderr_str = _decode(stderr)

            parts = []
            if stdout_str:
                parts.append(stdout_str.rstrip())
            if stderr_str:
                parts.append(f"[stderr]\n{stderr_str.rstrip()}")
            if proc.returncode != 0:
                parts.append(f"\n[exit code: {proc.returncode}]")

            return "\n".join(parts) if parts else f"(no output, exit code {proc.returncode})"
        except Exception as e:
            return f"Error executing command: {e}"

    @mcp.tool()
    async def start_background_command(command: str, workdir: str = "", label: str = "") -> str:
        """Start a long-running shell command and return immediately.

        Args:
            command: Shell command to start.
            workdir: Subdirectory within the working directory (empty = root).
            label: Optional short label for humans.
        """
        global BACKGROUND_COUNTER
        try:
            cwd = _require_inside(workdir, wd) if workdir else wd
            if not cwd.exists() or not cwd.is_dir():
                return f"Error: working directory not found: {cwd}"
            log_dir = wd / ".mcp_background"
            log_dir.mkdir(parents=True, exist_ok=True)
            BACKGROUND_COUNTER += 1
            job_id = f"bg_{int(time.time())}_{BACKGROUND_COUNTER}"
            stdout_path = log_dir / f"{job_id}.stdout.log"
            stderr_path = log_dir / f"{job_id}.stderr.log"
            stdout_file = stdout_path.open("w", encoding="utf-8", errors="replace")
            stderr_file = stderr_path.open("w", encoding="utf-8", errors="replace")
            creationflags = 0
            if platform.system().lower() == "windows":
                creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
            process = subprocess.Popen(
                command,
                cwd=str(cwd),
                shell=True,
                stdout=stdout_file,
                stderr=stderr_file,
                text=True,
                creationflags=creationflags,
            )
            stdout_file.close()
            stderr_file.close()
            BACKGROUND_JOBS[job_id] = {
                "process": process,
                "command": command,
                "cwd": str(cwd),
                "label": label,
                "started_at": time.time(),
                "stdout_path": str(stdout_path),
                "stderr_path": str(stderr_path),
            }
            return _json(_process_info(job_id, BACKGROUND_JOBS[job_id]))
        except (PermissionError, OSError) as e:
            return f"Error: {e}"

    @mcp.tool()
    async def background_command_status(task_id: str) -> str:
        """Get status for a command started by start_background_command.

        Args:
            task_id: Background command id returned by start_background_command.
        """
        job = BACKGROUND_JOBS.get(task_id)
        if not job:
            return f"Error: unknown background task: {task_id}"
        return _json(_process_info(task_id, job))

    @mcp.tool()
    async def background_command_output(
        task_id: str,
        stdout_offset: int = 0,
        stderr_offset: int = 0,
        max_chars: int = 20000,
    ) -> str:
        """Read stdout/stderr logs for a background command.

        Args:
            task_id: Background command id returned by start_background_command.
            stdout_offset: Character offset in stdout log.
            stderr_offset: Character offset in stderr log.
            max_chars: Maximum characters to read from each log.
        """
        job = BACKGROUND_JOBS.get(task_id)
        if not job:
            return f"Error: unknown background task: {task_id}"
        stdout_text, next_stdout = _read_text_slice(Path(job["stdout_path"]), stdout_offset, max_chars)
        stderr_text, next_stderr = _read_text_slice(Path(job["stderr_path"]), stderr_offset, max_chars)
        result = _process_info(task_id, job)
        result.update(
            {
                "stdout": stdout_text,
                "stderr": stderr_text,
                "next_stdout_offset": next_stdout,
                "next_stderr_offset": next_stderr,
            }
        )
        return _json(result)

    @mcp.tool()
    async def stop_background_command(task_id: str, force: bool = False) -> str:
        """Stop a command started by start_background_command.

        Args:
            task_id: Background command id returned by start_background_command.
            force: Kill immediately instead of graceful terminate.
        """
        job = BACKGROUND_JOBS.get(task_id)
        if not job:
            return f"Error: unknown background task: {task_id}"
        process: subprocess.Popen[str] = job["process"]
        if process.poll() is None:
            _stop_process_tree(process, force)
        return _json(_process_info(task_id, job))

    @mcp.tool()
    async def http_request(
        method: str,
        url: str,
        headers_json: str = "",
        body: str = "",
        timeout_seconds: float = 30.0,
        max_body_chars: int = 20000,
    ) -> str:
        """Make an HTTP request from the remote server.

        Args:
            method: HTTP method such as GET, POST, PUT, DELETE.
            url: Full http:// or https:// URL.
            headers_json: Optional JSON object of request headers.
            body: Optional text request body.
            timeout_seconds: Request timeout in seconds.
            max_body_chars: Maximum response body characters to return.
        """
        if not url.startswith(("http://", "https://")):
            return "Error: url must start with http:// or https://"
        try:
            headers: dict[str, str] = {}
            if headers_json.strip():
                loaded = json.loads(headers_json)
                if not isinstance(loaded, dict):
                    return "Error: headers_json must be a JSON object"
                headers = {str(key): str(value) for key, value in loaded.items()}
            payload = body.encode("utf-8") if body else None
            request = urllib.request.Request(url=url, data=payload, headers=headers, method=method.upper())
            try:
                with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
                    response_body = response.read()
                    status = response.status
                    reason = response.reason
                    response_headers = dict(response.headers.items())
            except urllib.error.HTTPError as response:
                response_body = response.read()
                status = response.code
                reason = response.reason
                response_headers = dict(response.headers.items())
            decoded = _decode(response_body)
            truncated = len(decoded) > max_body_chars
            result = {
                "status": status,
                "reason": reason,
                "headers": response_headers,
                "body": decoded[:max_body_chars],
                "body_truncated": truncated,
                "body_base64": base64.b64encode(response_body).decode("ascii") if truncated else "",
            }
            return _json(result)
        except (json.JSONDecodeError, OSError, ValueError) as e:
            return f"Error: {e}"

    @mcp.tool()
    async def grep_search(pattern: str, path: str = ".", include: str = "") -> str:
        """Search file contents using a regular expression within the working directory.

        Args:
            pattern: Regex pattern to search for.
            path: Directory or file relative to or inside the working directory.
            include: File glob pattern to filter (e.g. "*.py"). Empty = all files.
        """
        try:
            search_path = _require_inside(path, wd)
            if not search_path.exists():
                return f"Error: path not found: {path}"
        except PermissionError as e:
            return f"Error: {e}"

        regex = re.compile(pattern)
        include_filter = include if include else None

        files_to_search = []
        if search_path.is_file():
            files_to_search = [search_path]
        else:
            for root, dirs, files in os.walk(search_path):
                dirs[:] = [d for d in dirs if d not in {".git", ".venv", "__pycache__", ".mcp_background"}]
                for fname in files:
                    fpath = Path(root, fname)
                    if include_filter and not fnmatch.fnmatch(fname, include_filter):
                        continue
                    files_to_search.append(fpath)

        results = []
        for fpath in files_to_search:
            try:
                content = fpath.read_text(encoding="utf-8", errors="replace")
                for lineno, line in enumerate(content.splitlines(), start=1):
                    if regex.search(line):
                        rel = fpath.relative_to(wd)
                        results.append(f"{rel}:{lineno}: {line}")
            except Exception:
                pass

        if not results:
            return "(no matches)"
        return "\n".join(results)

    @mcp.tool()
    async def glob_search(pattern: str, path: str = ".") -> str:
        """Find files matching a glob pattern within the working directory.

        Args:
            pattern: Glob pattern (e.g. "**/*.py", "src/**/*.ts").
            path: Root directory relative to or inside the working directory.
        """
        try:
            root = _require_dir(path, wd)
        except (PermissionError, FileNotFoundError, NotADirectoryError) as e:
            return f"Error: {e}"

        results = sorted(root.glob(pattern))
        if not results:
            return "(no matches)"
        return "\n".join(str(p.relative_to(wd)) for p in results)

    @mcp.tool()
    async def get_file_info(path: str) -> str:
        """Get metadata about a file or directory within the working directory.

        Args:
            path: Path relative to or inside the working directory.
        """
        try:
            filepath = _require_inside(path, wd)
            if not filepath.exists():
                return f"Error: path not found: {path}"
        except PermissionError as e:
            return f"Error: {e}"

        stat = filepath.stat()
        info = {
            "path": str(filepath.relative_to(wd)),
            "type": "directory" if filepath.is_dir() else "file",
            "size": stat.st_size,
            "modified": stat.st_mtime,
            "permissions": oct(stat.st_mode)[-3:],
        }
        return _json(info)

    @mcp.tool()
    async def git_status(path: str = ".") -> str:
        """Run git status --short inside the working directory.

        Args:
            path: Directory inside the working directory to use as git cwd.
        """
        try:
            cwd = _require_dir(path, wd)
            proc = subprocess.run(
                ["git", "status", "--short"],
                cwd=str(cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            if proc.returncode != 0:
                return f"Error: {proc.stderr.strip()}"
            return proc.stdout.rstrip() or "(clean)"
        except (PermissionError, FileNotFoundError, subprocess.TimeoutExpired) as e:
            return f"Error: {e}"

    @mcp.tool()
    async def git_diff(path: str = ".", staged: bool = False, file_path: str = "", context_lines: int = 3) -> str:
        """Run git diff inside the working directory.

        Args:
            path: Directory inside the working directory to use as git cwd.
            staged: Show staged diff instead of unstaged diff.
            file_path: Optional file path to limit diff.
            context_lines: Number of context lines.
        """
        try:
            cwd = _require_dir(path, wd)
            cmd = ["git", "diff", f"--unified={max(context_lines, 0)}"]
            if staged:
                cmd.append("--cached")
            if file_path:
                target = _require_inside(file_path, wd)
                cmd.extend(["--", str(target.relative_to(cwd))])
            proc = subprocess.run(
                cmd,
                cwd=str(cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            if proc.returncode != 0:
                return f"Error: {proc.stderr.strip()}"
            return proc.stdout.rstrip() or "(no diff)"
        except (PermissionError, FileNotFoundError, ValueError, subprocess.TimeoutExpired) as e:
            return f"Error: {e}"

    @mcp.tool()
    async def run_diagnostics(path: str = ".", include: str = "*.py") -> str:
        """Run lightweight Python syntax diagnostics for files inside the working directory.

        Args:
            path: File or directory to check.
            include: Glob pattern for files when path is a directory; default *.py.
        """
        try:
            target = _require_inside(path, wd)
            if not target.exists():
                return f"Error: path not found: {path}"
            files: list[Path] = []
            if target.is_file():
                files = [target]
            else:
                for root, dirs, names in os.walk(target):
                    dirs[:] = [d for d in dirs if d not in {".git", ".venv", "__pycache__", ".mcp_background"}]
                    for name in names:
                        if fnmatch.fnmatch(name, include):
                            files.append(Path(root, name))
            errors = []
            for file in sorted(files):
                try:
                    py_compile.compile(str(file), doraise=True)
                except py_compile.PyCompileError as exc:
                    errors.append(f"{file.relative_to(wd)}: {exc.msg}")
            if errors:
                return "\n".join(errors)
            return f"OK: checked {len(files)} file(s)"
        except (PermissionError, OSError) as e:
            return f"Error: {e}"

    @mcp.tool()
    async def get_workdir() -> str:
        """Return the current working directory path."""
        return str(wd)

    return mcp


# Module-level global for `uv run mcp dev main.py`.
_current_wd = os.environ.get("MCP_WORKDIR") or os.getcwd()
mcp = create_server(_current_wd)


def main():
    parser = argparse.ArgumentParser(description="OpenCode MCP Server")
    parser.add_argument(
        "--workdir", "-w",
        help="Working directory (HTTP mode; default: current directory, stdio mode)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("MCP_PORT", "8000")),
        help="HTTP port for --workdir mode (default: 8000)",
    )
    args = parser.parse_args()

    wd = Path(args.workdir).resolve() if args.workdir else Path.cwd()
    if not wd.exists():
        print(f"Error: working directory does not exist: {wd}", file=sys.stderr)
        sys.exit(1)
    if not wd.is_dir():
        print(f"Error: not a directory: {wd}", file=sys.stderr)
        sys.exit(1)

    os.environ["MCP_WORKDIR"] = str(wd)
    global mcp
    mcp = create_server(str(wd), port=args.port)

    if args.workdir:
        # HTTP mode for remote access via opencode
        print(f"Working directory: {wd}")
        print(f"Starting opencode MCP server on http://0.0.0.0:{args.port} ...")
        print(f"Platform: {platform.system()} {platform.release()}")
        mcp.run(transport="streamable-http")
    else:
        # stdio mode for `mcp dev` / local usage
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
