"""Native command rendering, separate from document mutation and CLI output."""

import shlex


def hook_command(agent: str, executable: str, platform: str) -> str:
    if platform == "win32":
        if agent == "copilot":
            executable = "& '" + executable.replace("'", "''") + "'"
        else:
            executable = f'"{executable}"'
    else:
        executable = shlex.quote(executable)
    return f"{executable} --{agent}"


def configure_command(hook: dict, source: str, *, executable: str, rendered: str, platform: str) -> bool:
    """Stamp a setup-managed hook command with the source-agent CLI flag."""
    exec_form = platform == "win32" and source == "claude"
    desired_cmd = executable if exec_form else rendered
    changed = False
    if hook.get("command") != desired_cmd:
        hook["command"] = desired_cmd
        changed = True
    if exec_form:
        if hook.get("args") != ["--claude"]:
            hook["args"] = ["--claude"]
            changed = True
        if "shell" in hook:
            del hook["shell"]
            changed = True
    elif source == "claude" and "args" in hook:
        # Converting a managed Windows exec registration back to shell form.
        del hook["args"]
        changed = True
    if source == "codex" and platform == "win32" and hook.get("commandWindows") != desired_cmd:
        hook["commandWindows"] = desired_cmd
        changed = True
    env = hook.get("env")
    if isinstance(env, dict):
        next_env = dict(env)
        next_env.pop("IDE_OTEL_IDE_NAME", None)
        next_env.pop("IDE_OTEL_HOOK_SOURCE", None)
        if next_env:
            if next_env != env:
                hook["env"] = next_env
                changed = True
        else:
            hook.pop("env", None)
            changed = True
    return changed
