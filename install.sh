#!/usr/bin/env bash
# Link the skills into ~/.claude/skills, put `job` on PATH and register its Claude Code hooks.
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
  [[ -L ~/.local/bin/job ]] && rm ~/.local/bin/job && echo "unlinked ~/.local/bin/job"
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
  chmod +x "$repo/skills/job/job.py"
  ln -sf "$skills/job/job.py" ~/.local/bin/job && echo "linked ~/.local/bin/job"
  if command -v gnome-terminal >/dev/null; then       # app launcher entry: search "jobs"
    mkdir -p ~/.local/share/applications
    printf '%s\n' '[Desktop Entry]' 'Type=Application' 'Name=jobs' 'Comment=Live view of long-running jobs (job top)' \
      "Exec=gnome-terminal --title=jobs --geometry=112x32 -- $HOME/.local/bin/job top" 'Icon=utilities-system-monitor' \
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
base = "python3 -I ~/.claude/skills/job/job.py hook "
want = {"PreToolUse": ("Bash", "pre"), "SessionStart": (None, "session"), "UserPromptSubmit": (None, "prompt")}
hooks = cfg.setdefault("hooks", {})
for event, (matcher, arg) in want.items():
    groups = [g for g in hooks.get(event, []) if not any(h.get("command", "").startswith(base) for h in g.get("hooks", []))]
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
  for t in systemd-run uv aria2c gnome-terminal gdbus; do
    command -v "$t" >/dev/null || echo "note: $t not found (see README: Requirements)"
  done
fi
