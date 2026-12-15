"""Operator CLI: install / uninstall / status / test.

Commands:
  jarvis install     - write config, hook into ~/.claude/settings.json, install plist
  jarvis uninstall   - reverse install steps (keeps user data)
  jarvis status      - check daemon health
  jarvis test        - send a synthetic event to the daemon
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
import subprocess
import sys
import textwrap
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import httpx

import re

from .config import DEFAULT_CONFIG_PATH, expanduser, load_config

PLIST_LABEL = "com.jobin.jarvis"
PLIST_PATH = expanduser(f"~/Library/LaunchAgents/{PLIST_LABEL}.plist")
CLAUDE_SETTINGS_PATH = expanduser("~/.claude/settings.json")
CODEX_CONFIG_PATH = expanduser("~/.codex/config.toml")
JARVIS_DIR = expanduser("~/.jarvis")

# Sentinel comments wrap the block we own inside ~/.codex/config.toml so
# successive installs can find and replace the block without disturbing
# anything the user has hand-edited around it.
_CODEX_BLOCK_START = "# === jarvis:start ==="
_CODEX_BLOCK_END = "# === jarvis:end ==="
_CODEX_BLOCK_RE = re.compile(
    re.escape(_CODEX_BLOCK_START) + r".*?" + re.escape(_CODEX_BLOCK_END) + r"\n?",
    re.DOTALL,
)


def _is_our_hook(hook: dict) -> bool:
    """Match any entry whose command basename is jarvis-hook (legacy bare
    name or absolute path from a previous install in a different venv)."""
    return Path(hook.get("command", "")).name == "jarvis-hook"


_OUR_HOOK_TYPES = (
    "Notification",
    "UserPromptSubmit",
    "PostToolUse",
    "PostToolUseFailure",
    "SessionStart",
    "Stop",
    # Tier 1
    "PreCompact",
    "SubagentStart",
    # A turn ended on an API error; rate_limited or api_error by its `error`.
    "StopFailure",
    # Tier 2
    "SessionEnd",
    "PostCompact",
)

# Event names earlier installs wrote that Claude Code has never had (it warns
# about each at start-up). Every install and uninstall strips our entries
# from them so an upgraded machine is cleaned, not just appended to.
_RETIRED_HOOK_TYPES = (
    "RateLimitError",
    "MaxTurnsReached",
    "APIError",
    "SessionStop",
    "ContextWindowOverflow",
)


def _strip_our_hooks(hooks: dict, hook_type: str) -> list[dict]:
    """The bucket's entries with every jarvis-hook command removed; a matcher
    left with no commands is dropped."""
    kept_entries: list[dict] = []
    for matcher in hooks.get(hook_type, []):
        kept = [h for h in matcher.get("hooks", []) if not _is_our_hook(h)]
        if kept:
            kept_entries.append({**matcher, "hooks": kept})
    return kept_entries


def _strip_retired(hooks: dict) -> None:
    for hook_type in _RETIRED_HOOK_TYPES:
        if hook_type not in hooks:
            continue
        kept = _strip_our_hooks(hooks, hook_type)
        if kept:
            hooks[hook_type] = kept
        else:
            hooks.pop(hook_type)


def merge_claude_settings(existing: dict, hook_command: str) -> dict:
    """Install our hook entry into every bucket in `_OUR_HOOK_TYPES`,
    replacing any prior jarvis-hook entries there and leaving other tools'
    entries beside it; strip ours from the retired buckets.
    """
    out = copy.deepcopy(existing)
    hooks = out.setdefault("hooks", {})
    _strip_retired(hooks)
    for hook_type in _OUR_HOOK_TYPES:
        pruned = _strip_our_hooks(hooks, hook_type)
        pruned.append(
            {"matcher": "", "hooks": [{"type": "command", "command": hook_command}]}
        )
        hooks[hook_type] = pruned
    return out


def remove_from_claude_settings(existing: dict, hook_command: str) -> dict:
    """Strip our jarvis-hook entries from every hook bucket we install into,
    and from the retired ones.

    `hook_command` is accepted for signature compat; matching is by basename.
    """
    out = copy.deepcopy(existing)
    hooks = out.get("hooks", {})
    _strip_retired(hooks)
    for hook_type in _OUR_HOOK_TYPES:
        filtered = _strip_our_hooks(hooks, hook_type)
        if filtered:
            hooks[hook_type] = filtered
        else:
            hooks.pop(hook_type, None)
    return out


def _render_codex_block(hook_command: str, *, include_notify: bool) -> str:
    """Render the TOML snippet we own inside ~/.codex/config.toml.

    Includes `notify` (Codex's async per-turn webhook) and lifecycle
    hooks for the events that map cleanly onto our daemon's notification
    model. PreToolUse fires on every tool call; we let the daemon's
    dedup window handle the noise so each `[[hooks.PreToolUse]]` entry
    here is unconditional (matcher = ".*").

    `include_notify` is False when the user's file already sets `notify`:
    it is a single top-level key, and a duplicate makes the whole file
    unparseable, so Codex and ChatGPT refuse to start.
    """
    notify = f'notify = ["{hook_command}"]\n\n' if include_notify else ""
    return (
        f"{_CODEX_BLOCK_START}\n"
        "# Auto-generated by `jarvis install`. Anything between these\n"
        "# markers is replaced on the next install; remove via `jarvis uninstall`.\n"
        "\n"
        f"{notify}"
        "[[hooks.PreToolUse]]\n"
        'matcher = ".*"\n'
        "[[hooks.PreToolUse.hooks]]\n"
        'type = "command"\n'
        f'command = "{hook_command}"\n'
        "timeout = 5\n"
        "\n"
        "[[hooks.PermissionRequest]]\n"
        'matcher = ".*"\n'
        "[[hooks.PermissionRequest.hooks]]\n"
        'type = "command"\n'
        f'command = "{hook_command}"\n'
        "timeout = 5\n"
        "\n"
        "[[hooks.UserPromptSubmit]]\n"
        "[[hooks.UserPromptSubmit.hooks]]\n"
        'type = "command"\n'
        f'command = "{hook_command}"\n'
        "timeout = 5\n"
        "\n"
        "[[hooks.PostToolUse]]\n"
        "[[hooks.PostToolUse.hooks]]\n"
        'type = "command"\n'
        f'command = "{hook_command}"\n'
        "timeout = 5\n"
        "\n"
        "[[hooks.PostToolUseFailure]]\n"
        'matcher = ".*"\n'
        "[[hooks.PostToolUseFailure.hooks]]\n"
        'type = "command"\n'
        f'command = "{hook_command}"\n'
        "timeout = 5\n"
        "\n"
        "[[hooks.Stop]]\n"
        "[[hooks.Stop.hooks]]\n"
        'type = "command"\n'
        f'command = "{hook_command}"\n'
        "timeout = 5\n"
        "\n"
        "[[hooks.SessionStart]]\n"
        "[[hooks.SessionStart.hooks]]\n"
        'type = "command"\n'
        f'command = "{hook_command}"\n'
        "timeout = 5\n"
        "\n"
        "[[hooks.PreCompact]]\n"
        "[[hooks.PreCompact.hooks]]\n"
        'type = "command"\n'
        f'command = "{hook_command}"\n'
        "timeout = 5\n"
        "\n"
        "[[hooks.SubagentStart]]\n"
        "[[hooks.SubagentStart.hooks]]\n"
        'type = "command"\n'
        f'command = "{hook_command}"\n'
        "timeout = 5\n"
        "\n"
        "[[hooks.PostCompact]]\n"
        "[[hooks.PostCompact.hooks]]\n"
        'type = "command"\n'
        f'command = "{hook_command}"\n'
        "timeout = 5\n"
        f"{_CODEX_BLOCK_END}\n"
    )


def merge_codex_config(existing: str, hook_command: str) -> str:
    """Inject (or replace) our managed hook block in a Codex config.toml.

    TOML constrains where bare top-level keys (like `notify`) may appear:
    they must precede any `[section]` header. We therefore insert our
    block *before* the first section header in the user's file, after
    any existing top-level keys. If the block is already present we
    replace it in place. If there are no section headers we append at
    the end.

    A `notify` set outside our block (ChatGPT's Computer Use registers one)
    is kept, and ours is left out.
    """
    outside_block = tomllib.loads(_CODEX_BLOCK_RE.sub("", existing))
    block = _render_codex_block(
        hook_command, include_notify="notify" not in outside_block
    )
    if _CODEX_BLOCK_RE.search(existing):
        return _CODEX_BLOCK_RE.sub(block, existing)

    lines = existing.splitlines(keepends=True)
    insert_at = None
    for i, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith("["):
            insert_at = i
            break
    if insert_at is None:
        # No [section] headers — append (preserve trailing newline)
        sep = "\n" if existing and not existing.endswith("\n") else ""
        return existing + sep + "\n" + block

    # Drop trailing blank lines from the head so we don't accumulate them.
    head = "".join(lines[:insert_at]).rstrip() + "\n\n"
    tail = "".join(lines[insert_at:])
    return head + block + "\n" + tail


def remove_from_codex_config(existing: str) -> str:
    """Strip our managed block from a Codex config.toml; no-op if absent."""
    cleaned = _CODEX_BLOCK_RE.sub("", existing)
    # Collapse the double blank line we may have left behind.
    return re.sub(r"\n{3,}", "\n\n", cleaned)


def render_plist(label: str, program: str, log_dir: str, env: dict[str, str]) -> str:
    """Render a launchd plist for the daemon."""
    env_xml = "\n".join(
        f"        <key>{k}</key>\n        <string>{v}</string>"
        for k, v in env.items()
    )
    return textwrap.dedent(
        f"""\
        <?xml version="1.0" encoding="UTF-8"?>
        <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
        <plist version="1.0">
        <dict>
            <key>Label</key>
            <string>{label}</string>
            <key>ProgramArguments</key>
            <array>
                <string>{program}</string>
            </array>
            <key>RunAtLoad</key>
            <true/>
            <key>KeepAlive</key>
            <true/>
            <key>StandardOutPath</key>
            <string>{log_dir}/daemon.stdout.log</string>
            <key>StandardErrorPath</key>
            <string>{log_dir}/daemon.stderr.log</string>
            <key>EnvironmentVariables</key>
            <dict>
{env_xml}
            </dict>
        </dict>
        </plist>
        """
    )


# --- install wizard --------------------------------------------------------
#
# Goal: a first-time `jarvis install` should leave a working, opinionated
# setup with a one-screen Q&A — no editing config.toml by hand. Existing
# installs keep their config untouched unless the user passes --reconfigure.
# Both paths still patch the CC/Codex hooks and the launchd plist.


_HUMOR_LABELS: tuple[tuple[str, str], ...] = (
    ("deadpan", "Strictly formal — no jokes, no asides."),
    ("light wit", "A hint of dry wit when natural."),
    ("MCU Jarvis", "Banter-prone, occasional wry observation."),
    ("Tony-mode", "Openly sardonic; teases when warranted."),
)

# Wizard profile presets. The keys are stable identifiers used in
# recommendation logic; the values are the (llm_provider, llm_fallback,
# tts_provider, tts_fallback) tuples written into the rendered config.toml.
_PROFILES: dict[str, dict[str, str]] = {
    "local-zero-cost": {
        "label": "Local zero-cost (Ollama + CosyVoice)",
        "llm_provider": "ollama", "llm_fallback": "deepseek",
        "tts_provider": "cosyvoice", "tts_fallback": "say",
    },
    "cloud-cheap": {
        "label": "Cloud-cheap (DeepSeek + ElevenLabs)",
        "llm_provider": "deepseek", "llm_fallback": "ollama",
        "tts_provider": "elevenlabs", "tts_fallback": "say",
    },
    "say-only": {
        "label": "Offline floor (Ollama + macOS `say`)",
        "llm_provider": "ollama", "llm_fallback": "",
        "tts_provider": "say", "tts_fallback": "",
    },
}


@dataclass
class EnvScan:
    """Snapshot of what providers / assets are usable right now."""
    ollama_up: bool = False
    ollama_models: list[str] = field(default_factory=list)
    has_deepseek_key: bool = False
    has_anthropic_key: bool = False
    has_openai_key: bool = False
    has_elevenlabs_key: bool = False
    has_cosyvoice_model: bool = False
    has_xtts_model: bool = False
    has_jarvis_en_voice: bool = False
    has_jarvis_zh_voice: bool = False


def scan_environment(jarvis_dir: Path | None = None) -> EnvScan:
    """Quick non-blocking probe of the operator's setup.

    Pure-by-construction: it doesn't write anything. Used both by the
    wizard (to recommend a profile) and surfaced to the user as a
    one-screen summary at the top of install.
    """
    base = Path(jarvis_dir) if jarvis_dir else Path(JARVIS_DIR)
    scan = EnvScan(
        has_deepseek_key=bool(os.environ.get("DEEPSEEK_API_KEY")),
        has_anthropic_key=bool(os.environ.get("ANTHROPIC_API_KEY")),
        has_openai_key=bool(os.environ.get("OPENAI_API_KEY")),
        has_elevenlabs_key=bool(os.environ.get("ELEVENLABS_API_KEY")),
    )
    cosy_dir = base / "models" / "cosyvoice3-0.5b-candle"
    xtts_dir = base / "models" / "xtts-v2"
    scan.has_cosyvoice_model = cosy_dir.exists() and any(cosy_dir.iterdir()) if cosy_dir.exists() else False
    scan.has_xtts_model = xtts_dir.exists() and any(xtts_dir.iterdir()) if xtts_dir.exists() else False
    scan.has_jarvis_en_voice = (base / "voices" / "jarvis_en.wav").exists()
    scan.has_jarvis_zh_voice = (base / "voices" / "jarvis_zh.wav").exists()
    try:
        # trust_env=False: don't route the local probe via the system proxy
        # (see phrase/providers/ollama.py).
        r = httpx.get("http://localhost:11434/api/tags", timeout=1.0, trust_env=False)
        if r.status_code == 200:
            scan.ollama_up = True
            scan.ollama_models = [m["name"] for m in r.json().get("models", [])]
    except httpx.HTTPError:
        pass
    return scan


def recommend_profile(env: EnvScan) -> str:
    """Pick the most sensible profile for the detected environment.

    Priority: local-zero-cost > cloud-cheap > say-only. Local wins if BOTH
    Ollama is up AND CosyVoice weights are present (the only combo where
    the user pays no per-call cost and gets a high-quality voice). Cloud-
    cheap requires both an LLM key and ElevenLabs. Otherwise fall back to
    the offline floor so the user always gets *something* speakable.
    """
    if env.ollama_up and env.has_cosyvoice_model:
        return "local-zero-cost"
    has_any_cloud_llm = (
        env.has_deepseek_key or env.has_anthropic_key or env.has_openai_key
    )
    if has_any_cloud_llm and env.has_elevenlabs_key:
        return "cloud-cheap"
    return "say-only"


def _print_env_summary(env: EnvScan) -> None:
    def _tick(ok: bool) -> str:
        return "✓" if ok else "✗"

    print("\nEnvironment scan:")
    if env.ollama_up:
        models = ", ".join(env.ollama_models[:5]) if env.ollama_models else "no models pulled"
        print(f"  {_tick(True)} Ollama running ({models})")
    else:
        print(f"  {_tick(False)} Ollama not reachable on localhost:11434")
    keys = [
        ("DEEPSEEK_API_KEY", env.has_deepseek_key),
        ("ANTHROPIC_API_KEY", env.has_anthropic_key),
        ("OPENAI_API_KEY", env.has_openai_key),
        ("ELEVENLABS_API_KEY", env.has_elevenlabs_key),
    ]
    for k, v in keys:
        print(f"  {_tick(v)} {k} {'present' if v else 'missing'}")
    print(f"  {_tick(env.has_cosyvoice_model)} CosyVoice model weights")
    print(f"  {_tick(env.has_xtts_model)} XTTS model weights")
    print(f"  {_tick(env.has_jarvis_en_voice)} reference clip jarvis_en.wav")


# --- interactive prompt helpers --------------------------------------------


def _is_interactive() -> bool:
    """Wizard runs only when both stdin and stdout are TTYs. CI / piped
    invocations get the non-interactive path automatically."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def _prompt_str(question: str, default: str, *, interactive: bool) -> str:
    if not interactive:
        return default
    label = f"{question} [{default}]: " if default else f"{question}: "
    try:
        raw = input(label).strip()
    except EOFError:
        return default
    return raw or default


def _prompt_int_choice(
    question: str,
    labels: list[str],
    default_index: int,
    *,
    interactive: bool,
) -> int:
    """Numeric pick from a small enumerated list. Returns 0-based index."""
    if not interactive:
        return default_index
    print(question)
    for i, lbl in enumerate(labels):
        marker = "*" if i == default_index else " "
        print(f"  {marker} {i}) {lbl}")
    while True:
        try:
            raw = input(f"Pick [{default_index}]: ").strip()
        except EOFError:
            return default_index
        if not raw:
            return default_index
        if raw.isdigit() and 0 <= int(raw) < len(labels):
            return int(raw)
        print(f"  (enter 0–{len(labels) - 1}, or press Enter for default)")


def _prompt_yes_no(question: str, default: bool, *, interactive: bool) -> bool:
    if not interactive:
        return default
    hint = "[Y/n]" if default else "[y/N]"
    try:
        raw = input(f"{question} {hint}: ").strip().lower()
    except EOFError:
        return default
    if not raw:
        return default
    return raw[0] == "y"


# --- wizard ----------------------------------------------------------------


@dataclass
class WizardChoices:
    humor_level: int
    voice_language: str  # "en" | "zh" | "auto"
    city: str            # "" = auto-detect from timezone
    profile: str         # key of _PROFILES


def run_wizard(env: EnvScan, *, existing: dict | None, interactive: bool) -> WizardChoices:
    """Walk the user through humor / language / city / profile.

    `existing` carries the values we'd default to (loaded from the current
    config.toml). On a fresh install, pass None — defaults bake in.
    """
    if existing is None:
        existing = {}

    rec_profile = recommend_profile(env)
    if interactive:
        print(f"\nRecommended profile: {_PROFILES[rec_profile]['label']}")

    # 1) humor level
    cur_humor = int(existing.get("humor_level", 1))
    cur_humor = max(0, min(3, cur_humor))
    humor = _prompt_int_choice(
        "\nHow much wit should Jarvis allow himself?",
        [f"{label} — {desc}" for label, desc in _HUMOR_LABELS],
        default_index=cur_humor,
        interactive=interactive,
    )

    # 2) language
    langs = ["en", "zh", "auto"]
    lang_labels = [
        "English (matches the British voice clone)",
        "Chinese",
        "Auto — pick per event from content",
    ]
    cur_lang = existing.get("voice_language", "en")
    cur_lang_idx = langs.index(cur_lang) if cur_lang in langs else 0
    lang_idx = _prompt_int_choice(
        "\nWhich language should Jarvis speak?",
        lang_labels, default_index=cur_lang_idx, interactive=interactive,
    )

    # 3) city
    cur_city = existing.get("city", "")
    city = _prompt_str(
        "\nDefault city for weather (blank = auto-detect from timezone)",
        default=cur_city, interactive=interactive,
    )

    # 4) profile
    profile_keys = list(_PROFILES)
    profile_labels = [_PROFILES[k]["label"] for k in profile_keys]
    cur_profile = existing.get("profile") or rec_profile
    cur_profile_idx = profile_keys.index(cur_profile) if cur_profile in profile_keys \
        else profile_keys.index(rec_profile)
    profile_idx = _prompt_int_choice(
        "\nWhich provider profile?",
        profile_labels, default_index=cur_profile_idx, interactive=interactive,
    )

    return WizardChoices(
        humor_level=humor,
        voice_language=langs[lang_idx],
        city=city,
        profile=profile_keys[profile_idx],
    )


def _render_configured_toml(choices: WizardChoices, *, preserve: dict | None = None) -> str:
    """Render config.toml from wizard choices, optionally pulling forward
    a handful of cosmetic / tuned values from an existing config so the
    user doesn't lose a hand-set voice_id / ref_text / timesteps."""
    p = preserve or {}
    profile = _PROFILES[choices.profile]
    ref_text_en = p.get("ref_text_en", "")
    el_voice_id = p.get("elevenlabs_voice_id", "")
    n_timesteps = int(p.get("cosyvoice_n_timesteps", 5))
    return textwrap.dedent(f"""\
        # jarvis config.toml — written by `jarvis install` wizard.
        # Re-run with `jarvis install --reconfigure` to walk through again.
        [llm]
        provider = "{profile['llm_provider']}"
        fallback = "{profile['llm_fallback']}"

        [llm.deepseek]
        api_key_env = "DEEPSEEK_API_KEY"
        model = "deepseek-chat"

        [llm.ollama]
        base_url = "http://localhost:11434"
        model = "qwen3:8b"
        timeout_seconds = 30

        [tts]
        provider = "{profile['tts_provider']}"
        fallback = "{profile['tts_fallback']}"

        [tts.cosyvoice]
        model_dir = "~/.jarvis/models/cosyvoice3-0.5b-candle"
        ref_audio_zh = "~/.jarvis/voices/jarvis_zh.wav"
        ref_audio_en = "~/.jarvis/voices/jarvis_en.wav"
        ref_text_en = {json.dumps(ref_text_en, ensure_ascii=False)}
        n_timesteps = {n_timesteps}

        [tts.xtts]
        model_dir = "~/.jarvis/models/xtts-v2"
        ref_audio_zh = "~/.jarvis/voices/jarvis_zh.wav"
        ref_audio_en = "~/.jarvis/voices/jarvis_en.wav"
        device = "mps"

        [tts.elevenlabs]
        api_key_env = "ELEVENLABS_API_KEY"
        voice_id = "{el_voice_id}"
        model = "eleven_turbo_v2_5"

        [behavior]
        dedup_window_seconds = 10
        queue_max_size = 5
        voice_language = "{choices.voice_language}"
        # 0=deadpan, 1=light wit, 2=MCU Jarvis, 3=Tony-mode
        humor_level = {choices.humor_level}
        events = [
            "permission_prompt",
            "idle_prompt",
            "elicitation_dialog",
            "ask_user_question",
            "session_start",
            "session_resume",
            "tool_failure",
            # "task_complete" fires after every assistant turn — opt in by
            # adding it here to hear a brief "All done, sir."
            # Tier 1 lifecycle events — on by default.
            "context_compacting",
            "rate_limited",
            "subagent_spawned",
            # Tier 2 — opt in by uncommenting:
            # "api_error",
            # "session_end",
            # "context_compacted",
        ]
        phrase_target_chars = 70
        phrase_hard_cap = 120
        cancel_on_user_action = true
        # Silence events fired from inside a subagent's work (its tool calls,
        # failures, prompts). SubagentStart still announces the dispatch.
        mute_subagent_events = true
        # Drop LLM-phrased events older than this (seconds) at dequeue time,
        # so a backlog burst doesn't speak stale notifications. 0 disables.
        stale_event_max_age_seconds = 60.0

        [behavior.privacy]
        cloud_redaction = true

        [behavior.session_briefing]
        enabled = true
        city = "{choices.city}"
        weather_ttl_seconds = 600
        # When a fresh fetch fails, speak a previously fetched snapshot up to
        # this old rather than dropping to a time-only line.
        weather_stale_max_age_seconds = 7200
        min_interval_seconds = 0
        weather_timeout_seconds = 3.0

        # --- Optional phone/watch notifications (opt-in; off by default) ---
        # Push the spoken line to a webhook (Bark / ntfy / Slack / generic).
        # format = "bark" emits Bark-native title/body/group/level so iOS and
        # the mirrored Apple Watch push render cleanly; "generic" keeps the
        # flat JSON. See notify/webhook.py.
        # [webhook]
        # enabled = true
        # url = "https://api.day.app/<device-key>"
        # format = "bark"
        # events = []                # empty = push every spoken event
        # timeout_seconds = 5.0

        # ntfy actionable approvals: pushes carry Approve/Deny buttons that
        # POST a decision to `topic_reply`, which the daemon subscribes to —
        # no inbound access to the Mac needed. Topic names are bearer
        # secrets: use long random strings (or self-host ntfy). See
        # notify/remote.py.
        # [remote]
        # enabled = true
        # ntfy_base = "https://ntfy.sh"
        # topic_notify = "<long-random-secret-1>"
        # topic_reply = "<long-random-secret-2>"
        # events = ["permission_prompt", "ask_user_question", "elicitation_dialog"]
        # # Shell bridge run per decision with JARVIS_SESSION_ID /
        # # JARVIS_DECISION / JARVIS_CWD in the env. Empty = just speak an ack.
        # on_decision_cmd = ""
        # timeout_seconds = 5.0
        """)


def _extract_preservable(cfg_path: Path) -> dict:
    """Pull forward a handful of tuned values from an existing config so a
    re-run of the wizard doesn't blow them away. Best-effort — any parse
    failure leaves the dict empty and the wizard falls back to defaults.
    """
    if not cfg_path.exists():
        return {}
    try:
        cfg = load_config(cfg_path)
    except Exception:  # noqa: BLE001 — wizard must never abort on parse drift
        return {}
    return {
        "humor_level": cfg.behavior.humor_level,
        "voice_language": cfg.behavior.voice_language,
        "city": cfg.behavior.session_briefing.city,
        "ref_text_en": cfg.tts.cosyvoice.ref_text_en,
        "elevenlabs_voice_id": cfg.tts.elevenlabs.voice_id,
        "cosyvoice_n_timesteps": cfg.tts.cosyvoice.n_timesteps,
    }


def cmd_install(args: argparse.Namespace) -> int:
    # 1. Make jarvis dir tree
    base = Path(JARVIS_DIR)
    (base / "voices").mkdir(parents=True, exist_ok=True)
    (base / "models").mkdir(parents=True, exist_ok=True)
    (base / "logs").mkdir(parents=True, exist_ok=True)

    # 2. Wizard / config
    cfg_path = Path(DEFAULT_CONFIG_PATH)
    interactive = _is_interactive() and not getattr(args, "non_interactive", False)
    env = scan_environment(base)
    _print_env_summary(env)

    fresh = not cfg_path.exists()
    reconfigure = getattr(args, "reconfigure", False)
    run_the_wizard = fresh or reconfigure

    if run_the_wizard:
        existing = _extract_preservable(cfg_path) if cfg_path.exists() else None
        choices = run_wizard(env, existing=existing, interactive=interactive)
        rendered = _render_configured_toml(
            choices,
            preserve=existing or {},
        )
        if cfg_path.exists():
            backup = cfg_path.with_suffix(cfg_path.suffix + ".bak")
            shutil.copy2(cfg_path, backup)
            print(f"  backed up old config → {backup}")
        cfg_path.write_text(rendered, encoding="utf-8")
        print(f"  wrote {cfg_path} (humor={choices.humor_level}, "
              f"profile={choices.profile})")
    else:
        print(f"  (kept existing {cfg_path}; pass --reconfigure to re-run wizard)")

    # 3. Patch ~/.claude/settings.json
    settings_path = Path(CLAUDE_SETTINGS_PATH)
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    existing = {}
    if settings_path.exists():
        try:
            existing = json.loads(settings_path.read_text())
        except json.JSONDecodeError:
            print(f"!! could not parse {settings_path}, refusing to overwrite", file=sys.stderr)
            return 2
    hook_command = shutil.which("jarvis-hook")
    if not hook_command:
        print("!! jarvis-hook not on PATH — did you run `uv sync`?", file=sys.stderr)
        return 4
    merged = merge_claude_settings(existing, hook_command=hook_command)
    settings_path.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n")
    print(f"  patched {settings_path} (hook → {hook_command})")

    # 3b. Patch ~/.codex/config.toml if Codex CLI is on this machine.
    # We detect by file existence rather than `which codex` so a user who
    # has Codex's config dir but a non-PATH binary still gets wired up.
    codex_path = Path(CODEX_CONFIG_PATH)
    if codex_path.exists() or codex_path.parent.exists():
        codex_path.parent.mkdir(parents=True, exist_ok=True)
        existing_codex = codex_path.read_text(encoding="utf-8") if codex_path.exists() else ""
        merged_codex = merge_codex_config(existing_codex, hook_command=hook_command)
        codex_path.write_text(merged_codex, encoding="utf-8")
        print(f"  patched {codex_path} (Codex CLI detected)")
    else:
        print("  (no ~/.codex/ — skipping Codex hook setup)")

    # 4. Write plist
    program = shutil.which("jarvis-daemon")
    if not program:
        print("!! jarvis-daemon not on PATH — did you run `uv sync`?", file=sys.stderr)
        return 3
    plist_path = Path(PLIST_PATH)
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    # Harvest API keys from the operator's current env so launchd can see them
    env = {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"}
    harvest_keys = [
        "DEEPSEEK_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "ELEVENLABS_API_KEY",
    ]
    for k in harvest_keys:
        v = os.environ.get(k)
        if v:
            env[k] = v
            print(f"  baked {k} into plist")
    # XTTS imports coqui-tts which blocks on a TTY prompt for the CPML
    # license unless COQUI_TOS_AGREED is set. The daemon has no TTY, so
    # without this it would hang on first XTTS synth. CosyVoice doesn't
    # need it but the env var is harmless when unused.
    env["COQUI_TOS_AGREED"] = "1"
    plist_path.write_text(render_plist(PLIST_LABEL, program, str(base / "logs"), env))
    print(f"  wrote {plist_path}")

    # 5. Load plist
    subprocess.run(["launchctl", "unload", str(plist_path)], check=False)
    rc = subprocess.run(["launchctl", "load", str(plist_path)], check=False).returncode
    if rc != 0:
        print(f"!! launchctl load returned {rc}", file=sys.stderr)
        return rc

    print(
        "\nDone. Next steps:\n"
        f"  1. Place reference audio at {base / 'voices/jarvis_zh.wav'} and "
        f"{base / 'voices/jarvis_en.wav'}\n"
        f"  2. If you didn't have DEEPSEEK_API_KEY in your env when you ran install,\n"
        f"     set it now and re-run `jarvis install` (this re-bakes the plist).\n"
        f"  3. Restart Claude Code\n"
        f"  4. Run: jarvis test\n"
    )
    return 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    plist_path = Path(PLIST_PATH)
    if plist_path.exists():
        subprocess.run(["launchctl", "unload", str(plist_path)], check=False)
        plist_path.unlink()
        print(f"  removed {plist_path}")

    settings_path = Path(CLAUDE_SETTINGS_PATH)
    if settings_path.exists():
        try:
            existing = json.loads(settings_path.read_text())
            pruned = remove_from_claude_settings(existing, hook_command="jarvis-hook")
            settings_path.write_text(json.dumps(pruned, indent=2, ensure_ascii=False) + "\n")
            print(f"  cleaned {settings_path}")
        except json.JSONDecodeError:
            pass

    codex_path = Path(CODEX_CONFIG_PATH)
    if codex_path.exists():
        cleaned = remove_from_codex_config(codex_path.read_text(encoding="utf-8"))
        codex_path.write_text(cleaned, encoding="utf-8")
        print(f"  cleaned {codex_path}")

    if args.purge:
        base = Path(JARVIS_DIR)
        if base.exists():
            shutil.rmtree(base)
            print(f"  purged {base}")
    else:
        print(f"  (kept {JARVIS_DIR}; pass --purge to remove)")
    return 0


def _daemon_apply(cfg, command: str) -> bool:
    """Push a just-written state change to a running daemon.

    False when it is not reachable. Every caller stays correct without it —
    the file on disk is the source of truth and the daemon re-reads it — so
    an unreachable daemon is a note to the user, not a failure.
    """
    from .hook_client import _request_reply

    reply = _request_reply(
        cfg.paths.socket, {"command": command}, timeout_s=3.0,
    )
    return bool(reply and reply.get("ok"))


def _muted_note(cfg, notification_type: str = "idle_prompt") -> str | None:
    """A warning for commands that queue speech, when that speech will be
    swallowed by a mute. Without it `say` prints "queued" and nothing is
    heard, which looks exactly like the failure modes this daemon has had."""
    from . import mute

    return mute.muted_reason(mute.load(cfg.paths.mute_state), notification_type)


def cmd_mute(args: argparse.Namespace) -> int:
    """Silence everything for a while. Writes the state file (so it survives a
    daemon restart and works while the daemon is down), then tells a running
    daemon to cut whatever it is saying right now."""
    from . import mute
    from .config import load_config

    cfg = load_config(DEFAULT_CONFIG_PATH)
    if args.forever and args.duration:
        print(
            f"pass a duration or --forever, not both (got {args.duration!r})",
            file=sys.stderr,
        )
        return 1
    if args.forever:
        seconds = None
    else:
        try:
            seconds = (
                mute.parse_duration(args.duration) if args.duration
                else mute.DEFAULT_MUTE_SECONDS
            )
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 1

    expiry = mute.set_global(cfg.paths.mute_state, seconds)
    if seconds is None:
        print("muted indefinitely — silent until `jarvis unmute`")
    else:
        print(
            f"muted for {mute.format_duration(seconds)} — "
            f"{mute.format_expiry(expiry)}; `jarvis unmute` ends it early"
        )
    if not _daemon_apply(cfg, "reload_mute"):
        print("daemon not reachable — the mute holds when it next starts")
    return 0


def cmd_unmute(args: argparse.Namespace) -> int:
    """Lift every mute, global and per-type."""
    from . import mute
    from .config import load_config

    cfg = load_config(DEFAULT_CONFIG_PATH)
    if mute.clear_all(cfg.paths.mute_state):
        print("unmuted — Jarvis speaks again")
    else:
        print("nothing was muted")
    _daemon_apply(cfg, "reload_mute")
    return 0


def _events_block(lines: list[str]) -> tuple[int, int]:
    """Line range (exclusive of the brackets) of `events = [...]` inside the
    `[behavior]` section. Raises ValueError with a user-facing message.

    Scoped to `[behavior]` on purpose: `[webhook]` has an `events` list too,
    and editing the wrong one silently changes what reaches the user's phone.
    """
    start = next(
        (i for i, ln in enumerate(lines) if ln.strip() == "[behavior]"), None,
    )
    if start is None:
        raise ValueError("no [behavior] section — run `jarvis install`")
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")),
        len(lines),
    )
    open_i = next(
        (i for i in range(start + 1, end)
         if re.match(r"^\s*events\s*=\s*\[", lines[i])),
        None,
    )
    if open_i is None:
        raise ValueError("no `events = [` list in [behavior]")
    if "]" in lines[open_i]:
        raise ValueError(
            "the [behavior].events list is written on one line; put one entry "
            "per line (or edit it by hand) so this command can edit single "
            "entries without rewriting your comments"
        )
    close_i = next(
        (i for i in range(open_i + 1, end) if re.match(r"^\s*\]", lines[i])), None,
    )
    if close_i is None:
        raise ValueError("the [behavior].events list is never closed")
    return open_i + 1, close_i


def _set_event_enabled(cfg_path: Path, ntype: str, enabled: bool) -> str:
    """Turn one event type on or off in config.toml, by line surgery.

    An entry is switched off by commenting it out rather than deleting it,
    and on by uncommenting. That preserves the list's own comments — this
    file records WHY entries are there (`task_complete` carries the note
    about three days of silence) — and it matches how the generated config
    already ships its opt-in Tier 2 entries: commented out, "opt in by
    uncommenting". Returns a line describing what changed.
    """
    text = cfg_path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    first, last = _events_block(lines)
    on_re = re.compile(rf'^(\s*)"{re.escape(ntype)}"\s*,?\s*$')
    off_re = re.compile(rf'^(\s*)#\s*"{re.escape(ntype)}"\s*,?\s*$')

    for i in range(first, last):
        if (m := on_re.match(lines[i])) is not None:
            if enabled:
                return f"{ntype} was already on"
            lines[i] = f'{m.group(1)}# "{ntype}",\n'
            break
        if (m := off_re.match(lines[i])) is not None:
            if not enabled:
                return f"{ntype} was already off"
            lines[i] = f'{m.group(1)}"{ntype}",\n'
            break
    else:
        if not enabled:
            return f"{ntype} was already off (not in the list)"
        # Indent like the entry above it, falling back to the closing
        # bracket's indent plus two.
        indent = "  "
        for i in range(first, last):
            if (m := re.match(r"^(\s*)\S", lines[i])) is not None:
                indent = m.group(1)
                break
        lines.insert(last, f'{indent}"{ntype}",\n')

    cfg_path.write_text("".join(lines), encoding="utf-8")
    return f"{ntype} turned {'on' if enabled else 'off'} in {cfg_path}"


def cmd_events(args: argparse.Namespace) -> int:
    """Show which event types speak, and switch one on or off.

    `off <type>` edits config.toml and is permanent; `off <type> <duration>`
    parks a timed mute in the state file instead and leaves config alone.
    """
    from typing import get_args

    from . import mute
    from .config import load_config
    from .types import NotificationType

    known = list(get_args(NotificationType))
    cfg_path = Path(DEFAULT_CONFIG_PATH).expanduser()
    cfg = load_config(cfg_path)
    mute_path = cfg.paths.mute_state

    if args.action is None:
        muted = mute.describe(mute.load(mute_path))
        blanket = muted.get("all")
        if blanket:
            print(f"ALL announcements are muted {blanket}\n")
        for ntype in known:
            on = ntype in cfg.behavior.events
            note = f"   (muted {muted[ntype]})" if ntype in muted else ""
            print(f"  {'on ' if on else 'off'}  {ntype}{note}")
        print("\nturn one off:   jarvis events off task_complete")
        print("just for a bit: jarvis events off task_complete 2h")
        print("turn it back on: jarvis events on task_complete")
        return 0

    ntype = args.type
    if ntype is None:
        print(f"`events {args.action}` needs an event type", file=sys.stderr)
        print(f"known types: {', '.join(known)}", file=sys.stderr)
        return 1
    if ntype not in known:
        print(f"unknown event type {ntype!r}", file=sys.stderr)
        print(f"known types: {', '.join(known)}", file=sys.stderr)
        return 1
    if args.action == "on" and args.duration:
        print(
            "a duration only makes sense with `off` — `events on` is "
            "unconditional",
            file=sys.stderr,
        )
        return 1

    if args.action == "off" and args.duration:
        try:
            seconds = mute.parse_duration(args.duration)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 1
        expiry = mute.set_type(mute_path, ntype, seconds)
        print(
            f"{ntype} muted for {mute.format_duration(seconds)} — "
            f"{mute.format_expiry(expiry)} (config unchanged)"
        )
        _daemon_apply(cfg, "reload_mute")
        return 0

    if args.action == "on" and mute.clear_type(mute_path, ntype):
        print(f"{ntype}: timed mute lifted")
        _daemon_apply(cfg, "reload_mute")

    try:
        print(_set_event_enabled(cfg_path, ntype, args.action == "on"))
    except (ValueError, OSError) as exc:
        print(f"cannot edit {cfg_path}: {exc}", file=sys.stderr)
        return 1
    if not _daemon_apply(cfg, "reload_behavior"):
        print("daemon not reachable — applies when it next starts")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    try:
        r = httpx.get("http://127.0.0.1:9527/health", timeout=1.0)
        print(json.dumps(r.json(), indent=2, ensure_ascii=False))
        return 0
    except httpx.HTTPError as exc:
        print(f"daemon unreachable: {exc}", file=sys.stderr)
        return 1


def cmd_test(args: argparse.Namespace) -> int:
    import socket as _socket

    from .config import load_config

    cfg = load_config(DEFAULT_CONFIG_PATH)
    payload = {
        "notification_type": args.event,
        "tool_name": args.tool,
        "tool_input": {},
        "cwd": os.getcwd(),
        "session_id": "test",
    }
    s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    try:
        s.connect(cfg.paths.socket)
        s.sendall((json.dumps(payload) + "\n").encode())
        print(f"sent {args.event} ({args.tool}) to {cfg.paths.socket}")
        return 0
    except OSError as exc:
        print(f"failed: {exc}", file=sys.stderr)
        return 1
    finally:
        s.close()


def cmd_say(args: argparse.Namespace) -> int:
    """Manual one-shot trigger for cases CC doesn't cover (e.g. an assistant
    that wants to alert the user before showing an AskUserQuestion UI).

    Sends a synthetic `idle_prompt` event; `--reason` gets stuffed into
    `tool_name` so the dedup hash is unique per call (no 10s collision) and
    so the LLM has a hint about why it's speaking.
    """
    import socket as _socket
    import uuid

    from .config import load_config

    cfg = load_config(DEFAULT_CONFIG_PATH)
    reason = args.reason or f"manual-{uuid.uuid4().hex[:8]}"
    payload: dict = {
        "notification_type": "idle_prompt",
        "tool_name": reason,
        "tool_input": {},
        "cwd": os.getcwd(),
        "session_id": "manual",
    }
    if args.text:
        payload["text"] = args.text
        payload["lang"] = args.lang
    if args.voice:
        payload["voice_id"] = args.voice
    s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    try:
        s.connect(cfg.paths.socket)
        s.sendall((json.dumps(payload) + "\n").encode())
        if args.text:
            print(f"queued say (text={args.text!r}, lang={args.lang})")
        else:
            print(f"queued say (reason={reason!r}, LLM will phrase it)")
        if (note := _muted_note(cfg)) is not None:
            print(f"...but you won't hear it: {note}", file=sys.stderr)
        return 0
    except OSError as exc:
        print(f"failed: {exc}", file=sys.stderr)
        return 1
    finally:
        s.close()


def cmd_tone(args: argparse.Namespace) -> int:
    """Adjust humor_level live: rewrite config.toml, hot-reload the daemon's
    [behavior] section over the socket, and (unless --quiet) have Jarvis speak
    a preview line in the new tone so the change is audible immediately."""
    import socket as _socket

    from .config import load_config
    from .hook_client import _request_reply

    cfg_path = Path(DEFAULT_CONFIG_PATH).expanduser()

    if args.level is None:
        cfg = load_config(cfg_path)
        cur = max(0, min(3, cfg.behavior.humor_level))
        print(f"current tone: {cur} — {_HUMOR_LABELS[cur][0]}")
        for i, (label, desc) in enumerate(_HUMOR_LABELS):
            marker = "*" if i == cur else " "
            print(f" {marker} {i}  {label:<10} {desc}")
        print("set with: jarvis tone <0-3>")
        return 0

    level = args.level
    try:
        text = cfg_path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"cannot read {cfg_path}: {exc}", file=sys.stderr)
        return 1
    new_text, n = re.subn(
        r"(?m)^(\s*humor_level\s*=\s*)\d+", rf"\g<1>{level}", text,
    )
    if n == 0:
        print(
            f"no `humor_level = N` line in {cfg_path} — run "
            "`jarvis install --reconfigure` first",
            file=sys.stderr,
        )
        return 1
    cfg_path.write_text(new_text, encoding="utf-8")
    print(f"tone set to {level} — {_HUMOR_LABELS[level][0]}")

    cfg = load_config(cfg_path)
    reply = _request_reply(
        cfg.paths.socket, {"command": "reload_behavior"}, timeout_s=3.0,
    )
    if not (reply and reply.get("ok")):
        print("daemon not reachable — the new tone applies on its next start")
        return 0
    print("daemon reloaded — live now")

    if args.quiet:
        return 0
    if (note := _muted_note(cfg)) is not None:
        print(f"no preview — {note}")
        return 0
    # Preview: a synthetic idle_prompt phrased by the LLM under the NEW
    # humor level. Unique tool_name defeats the dedup window on repeat runs.
    import uuid as _uuid

    payload = {
        "notification_type": "idle_prompt",
        "tool_name": f"tone-preview-{_uuid.uuid4().hex[:8]}",
        "tool_input": {},
        "cwd": os.getcwd(),
        "session_id": "tone-preview",
    }
    s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    try:
        s.connect(cfg.paths.socket)
        s.sendall((json.dumps(payload) + "\n").encode())
        print("preview queued — you should hear the new tone shortly")
    except OSError:
        pass
    finally:
        s.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="jarvis")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_install = sub.add_parser("install")
    p_install.add_argument(
        "--reconfigure", action="store_true",
        help="re-run the setup wizard even when config.toml already exists",
    )
    p_install.add_argument(
        "--non-interactive", action="store_true",
        help="skip all prompts; take defaults (current values when present)",
    )
    p_install.set_defaults(func=cmd_install)
    p_un = sub.add_parser("uninstall")
    p_un.add_argument("--purge", action="store_true", help="also remove ~/.jarvis/")
    p_un.set_defaults(func=cmd_uninstall)
    sub.add_parser("status").set_defaults(func=cmd_status)
    p_test = sub.add_parser("test")
    p_test.add_argument("--event", default="permission_prompt")
    p_test.add_argument("--tool", default="Bash")
    p_test.set_defaults(func=cmd_test)
    p_say = sub.add_parser(
        "say",
        help="manually trigger Jarvis to speak (bypasses dedup; for events CC's "
        "Notification hook doesn't cover, eg AskUserQuestion)",
    )
    p_say.add_argument(
        "--reason",
        default=None,
        help="short label that flows into the LLM prompt as `tool_name`",
    )
    p_say.add_argument(
        "--text",
        default=None,
        help="speak this exact text; skips the LLM entirely",
    )
    p_say.add_argument(
        "--lang",
        default="en",
        choices=["en", "zh"],
        help="language of --text (default: en); ignored without --text",
    )
    p_say.add_argument(
        "--voice",
        default=None,
        help="per-call TTS voice override (eg an ElevenLabs voice_id or a "
        "macOS `say` voice name like Karen); defaults to config",
    )
    p_say.set_defaults(func=cmd_say)
    p_tone = sub.add_parser(
        "tone",
        help="show or set Jarvis's humor level (0-3) — applies live, no "
        "daemon restart",
    )
    p_tone.add_argument(
        "level", nargs="?", type=int, choices=[0, 1, 2, 3], default=None,
        help="0=deadpan 1=light wit 2=MCU Jarvis 3=Tony-mode; omit to show",
    )
    p_tone.add_argument(
        "--quiet", action="store_true",
        help="skip the spoken preview line after applying",
    )
    p_tone.set_defaults(func=cmd_tone)
    p_mute = sub.add_parser(
        "mute",
        help="silence Jarvis for a while (default 30m; `mute 2h`, `mute 7d`)",
    )
    p_mute.add_argument(
        "duration", nargs="?", default=None,
        help="how long: 60s, 30m, 1h, 7d (a bare number means minutes); "
        "omit for 30m",
    )
    p_mute.add_argument(
        "--forever", action="store_true",
        help="stay muted until `jarvis unmute` — no expiry",
    )
    p_mute.set_defaults(func=cmd_mute)
    sub.add_parser(
        "unmute", help="lift every mute, global and per-event-type",
    ).set_defaults(func=cmd_unmute)
    p_events = sub.add_parser(
        "events",
        help="show which event types speak; turn one on or off (permanently, "
        "or for a duration)",
    )
    p_events.add_argument(
        "action", nargs="?", choices=["on", "off"], default=None,
        help="omit to list the current state",
    )
    p_events.add_argument(
        "type", nargs="?", default=None,
        help="event type, eg task_complete",
    )
    p_events.add_argument(
        "duration", nargs="?", default=None,
        help="with `off`: mute it for this long (60s/30m/1h/7d) instead of "
        "editing config.toml",
    )
    p_events.set_defaults(func=cmd_events)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
