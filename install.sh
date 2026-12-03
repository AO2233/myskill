#!/usr/bin/env bash
# Link the skills into ~/.claude/skills, put `job` and `job-top` on PATH and register job's Claude Code hooks.
# Safe to re-run. Uninstall: ./install.sh --uninstall
set -euo pipefail
repo=$(cd "$(dirname "$0")" && pwd)
skills=~/.claude/skills
settings=~/.claude/settings.json

if [[ ${1:-} == --uninstall ]]; then
  for d in "$repo"/skills/*/; do
    n=$(basename "$d")
    [[ -L $skills/$n ]] && rm "$skills/$n" && echo "unlinked $skills/$n"
  done
  for t in job job-top; do
    [[ -L ~/.local/bin/$t ]] && rm ~/.local/bin/$t && echo "unlinked ~/.local/bin/$t"
  done
  rm -f ~/.local/share/applications/job-top.desktop
  mode=remove
else
  mkdir -p "$skills" ~/.local/bin
  for d in "$repo"/skills/*/; do
    n=$(basename "$d")
    if [[ -e $skills/$n && ! -L $skills/$n ]]; then
      echo "skip $n: $skills/$n exists and is not a link (move it away first)" >&2
      continue
    fi
    ln -sfn "${d%/}" "$skills/$n" && echo "linked $skills/$n"
  done
  chmod +x "$repo"/skills/job/bin/*
  for t in job job-top; do
    ln -sfn "$skills/job/bin/$t" ~/.local/bin/$t && echo "linked ~/.local/bin/$t"
  done
  if command -v gnome-terminal >/dev/null; then       # app launcher entry: search "jobs"
    mkdir -p ~/.local/share/applications
    printf '%s\n' '[Desktop Entry]' 'Type=Application' 'Name=jobs' 'Comment=Live view of long-running jobs (job top)' \
      "Exec=gnome-terminal --title=jobs --geometry=120x36 -- $HOME/.local/bin/job-top" 'Icon=utilities-system-monitor' \
      'Terminal=false' 'Categories=System;Monitor;' 'Keywords=job;top;progress;download;' \
      > ~/.local/share/applications/job-top.desktop && echo "added app launcher entry: jobs"
  fi
  mode=add
fi

# hooks: merged by command string, so other hooks in settings.json are kept
python3 - "$settings" "$mode" <<'PY'
import json, os, sys
path, mode = sys.argv[1], sys.argv[2]
cfg = json.load(open(path)) if os.path.exists(path) else {}
base = "python3 -I ~/.claude/skills/job/bin/job-hook "
ours = (base, "python3 -I ~/.claude/skills/job/job.py hook ")      # the second: an older hook command, replaced
want = {"PreToolUse": ("Bash", "pre"), "SessionStart": (None, "session"), "UserPromptSubmit": (None, "prompt")}
hooks = cfg.setdefault("hooks", {})
for event, (matcher, arg) in want.items():
    groups = [g for g in hooks.get(event, []) if not any(h.get("command", "").startswith(ours) for h in g.get("hooks", []))]
    if mode == "add":
        g = {"hooks": [{"type": "command", "command": base + arg, "timeout": 10}]}
        if matcher:
            g = {"matcher": matcher, **g}
        groups.append(g)
    if groups:
        hooks[event] = groups
    else:
        hooks.pop(event, None)
if not hooks:
    cfg.pop("hooks")
tmp = path + ".tmp"
with open(tmp, "w") as f:
    json.dump(cfg, f, indent=2, ensure_ascii=False)
    f.write("\n")
os.replace(tmp, path)
print(("registered" if mode == "add" else "removed") + " job hooks in " + path)
PY

if [[ $mode == add ]]; then
  for t in tmux systemd-run uv gnome-terminal gdbus; do
    command -v "$t" >/dev/null || echo "note: $t not found (see README: Requirements)"
  done
fi
