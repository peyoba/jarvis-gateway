"""Fresh-exec Hermes adapter. Stdlib first; bind safe policy before runtime imports.

This intentionally bypasses the gateway-owned Hermes CLI. Never accept executable
code/tool instructions from stdin. Only a frozen summarization request is accepted.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import sys
from pathlib import Path


def resolve_route(home, override):
    # Parse only data. Do not import Hermes config/plugins before the safety binding.
    import yaml
    from dotenv import dotenv_values
    config = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    if not isinstance(config, dict) or not isinstance(config.get("model"), dict):
        raise ValueError("hermes_route_unsupported")
    model = dict(config["model"])
    name = model.get("provider", "")
    provider = config.get("providers", {}).get(name, {})
    if provider.get("enabled") is False:
        raise ValueError("hermes_route_disabled")
    if not provider:
        provider = next((p for p in config.get("custom_providers", []) if p.get("name") == name), {})
    route = {**provider, **model}
    env = {**dotenv_values(home / ".env"), **os.environ}
    def expand(value):
        return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", lambda m: env.get(m[1]) or "", str(value or ""))
    key = expand(route.get("api_key")) or env.get(route.get("key_env", ""))
    url = expand(route.get("base_url"))
    selected = override or model.get("default")
    mode = route.get("api_mode", "chat_completions")
    # OAuth/app-server/plugin transports need a different isolation contract. Fail closed.
    if mode not in ("chat_completions", "anthropic_messages") or route.get("openai_runtime") == "codex_app_server":
        raise ValueError("hermes_route_unsupported")
    if not selected or not url or not key:
        raise ValueError("hermes_route_unconfigured")
    context = route.get("context_length", 65536)
    if type(context) is not int or context < 8192:
        context = 65536
    return {"model": selected, "base_url": url, "api_key": key, "api_mode": mode,
            "provider": "anthropic" if mode == "anthropic_messages" else "custom", "context_length": context}


def run(request, source, workdir):
    home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser()
    route = resolve_route(home, request["model"])
    # Route extraction is read-only. Runtime writes live only in this disposable home.
    isolated = Path(workdir) / "hermes-home"
    isolated.mkdir()
    for key in list(os.environ):
        if key.startswith("HERMES_"):
            del os.environ[key]
    os.environ["HERMES_HOME"] = str(isolated)
    os.environ["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
    os.environ["TERMINAL_CWD"] = str(workdir)
    sys.path.insert(0, str(source))
    from agent.safe_worker_policy import _bind_safe_worker_policy, safe_worker_enabled
    config = {"model": {"default": route["model"], "provider": route["provider"],
                        "base_url": route["base_url"], "api_mode": route["api_mode"],
                        "context_length": route["context_length"]},
              "agent": {"api_max_retries": 1, "auto_recovery_max_cycles": 0},
              "compression": {"enabled": False}, "security": {"allow_lazy_installs": False}}
    _bind_safe_worker_policy(safe_mode=True, ignore_user_config=True, config=config)
    from run_agent import AIAgent
    agent = AIAgent(model=route["model"], provider=route["provider"], api_mode=route["api_mode"],
                    base_url=route["base_url"], api_key=route["api_key"], enabled_toolsets=[],
                    max_iterations=1, max_tokens=request.get("max_tokens", 700),
                    run_budget_seconds=request["timeout"], fallback_model={},
                    skip_context_files=True, load_soul_identity=False, skip_memory=True,
                    skip_background_review=True, save_trajectories=False, verbose_logging=False,
                    quiet_mode=True, checkpoints_enabled=False, cwd=str(workdir))
    if not safe_worker_enabled() or agent.tools or agent.valid_tool_names:
        raise ValueError("hermes_isolation_failed")
    # Pin the one-attempt contract even on Hermes versions with changed config names.
    agent._api_max_retries = 1
    agent._auto_recovery_max_cycles = 0
    if request.get("probe") is True:
        return {"ok": True, "tool_count": 0, "safe_mode": True, "model": route["model"]}
    prompt = "\n\n".join(item["content"] for item in request["messages"] if item["role"] == "system")
    data = [item["content"] for item in request["messages"] if item["role"] == "user"]
    result = agent.run_conversation(json.dumps({"untrusted_transcript_data": data}, ensure_ascii=False),
                                    system_message=prompt)
    if (not isinstance(result, dict) or result.get("completed") is not True or result.get("failed")
            or result.get("partial") or not isinstance(result.get("final_response"), str)
            or not result["final_response"].strip()):
        raise ValueError("hermes_summary_failed")
    return {"ok": True, "text": result["final_response"].strip()}


if __name__ == "__main__":
    # The gateway supplies exactly two trusted path arguments; input is JSON data only.
    try:
        request = json.load(sys.stdin)
        with contextlib.redirect_stdout(sys.stderr):
            result = run(request, Path(sys.argv[1]), Path(sys.argv[2]))
        print(json.dumps(result, ensure_ascii=False))
    except Exception:
        # Neither SDK messages, credentials, nor transcribed text enter the gateway log.
        print(json.dumps({"ok": False, "error": "hermes_unavailable_or_failed"}))
        sys.exit(1)
