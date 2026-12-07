#!/usr/bin/env bash
# Link the skills into ~/.claude/skills, put their commands on PATH and register their Claude Code hooks.
# Safe to re-run. Uninstall: ./install.sh --uninstall
set -euo pipefail
repo=$(cd "$(dirname "$0")" && pwd)
skills=~/.claude/skills
settings=~/.claude/settings.json
tools=(skills/job/bin/job skills/job/bin/job-top skills/shot/bin/shot hooks/cc-peers)

if [[ ${1:-} == --uninstall ]]; then
  for d in "$repo"/skills/*/; do
    n=$(basename "$d")
    [[ -L $skills/$n ]] && rm "$skills/$n" && echo "unlinked $skills/$n"
  done
  for t in "${tools[@]}"; do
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
  chmod +x "$repo"/skills/*/bin/* "$repo"/hooks/*
  for t in "${tools[@]}"; do
    ln -sfn "$repo/${t}" ~/.local/bin/${t##*/} && echo "linked ~/.local/bin/${t##*/}"
  done
  mkdir -p ~/.local/share/applications                # app launcher entry: search "jobs" (default terminal)
  printf '%s\n' '[Desktop Entry]' 'Type=Application' 'Name=jobs' 'Comment=Live view of long-running jobs (job top)' \
    "Exec=$HOME/.local/bin/job-top" 'Icon=utilities-system-monitor' \
    'Terminal=true' 'Categories=System;Monitor;' 'Keywords=job;top;progress;download;' \
    > ~/.local/share/applications/job-top.desktop && echo "added app launcher entry: jobs"
  mode=add
fi

# hooks: merged by command string, so other hooks in settings.json are kept
python3 - "$settings" "$mode" "$repo" <<'PY'
import json, os, sys
path, mode, repo = sys.argv[1:4]
cfg = json.load(open(path)) if os.path.exists(path) else {}
job = "python3 -I ~/.claude/skills/job/bin/job-hook "
peers = f"python3 -I {repo}/hooks/cc-peers "
ours = (job, peers, "python3 -I ~/.claude/skills/job/job.py hook ", "python3 -I ~/Project/cc-peers/cc-peers ",
        "python3 -I ~/.claude/skills/peers/bin/cc-peers ")  # older ones replaced
want = {"PreToolUse": ("Bash", [job + "pre"]), "SessionStart": (None, [job + "session", peers + "session"]),
        "UserPromptSubmit": (None, [job + "prompt", peers + "prompt"])}
hooks = cfg.setdefault("hooks", {})
for event, (matcher, cmds) in want.items():
    groups = []
    for g in hooks.get(event, []):                     # drop our hooks, keep everyone else's
        g["hooks"] = [h for h in g.get("hooks", []) if not h.get("command", "").startswith(ours)]
        if g["hooks"]:
            groups.append(g)
    if mode == "add":
        g = {"hooks": [{"type": "command", "command": c, "timeout": 10} for c in cmds]}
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
print(("registered" if mode == "add" else "removed") + " hooks in " + path)
PY

if [[ $mode == add ]]; then
  for t in tmux systemd-run uv gdbus gnome-screenshot magick; do
    command -v "$t" >/dev/null || echo "note: $t not found (see README: Requirements)"
  done
fi
