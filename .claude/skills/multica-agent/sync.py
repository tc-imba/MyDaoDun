#!/usr/bin/env python3
"""Idempotently start the Multica daemon and create/maintain the MyDaoDun agents.

Run with any Python 3 (stdlib only):
    python .claude/skills/multica-agent/sync.py                      # daemon + skills + agents
    python .claude/skills/multica-agent/sync.py --no-daemon
    python .claude/skills/multica-agent/sync.py --import-design-skills  # also (re)import gd-* skills

What it does:
  1. Ensures the local Multica daemon is running (registers this machine as a runtime).
  2. Imports/updates the `cocos-creator-dev` workspace skill from the local skill dir.
     With --import-design-skills, also imports the gd-* game-design suite from
     MULTICA_DESIGN_SKILLS_DIR (a one-time-ish workspace bootstrap).
  3. Archives any legacy agents (renamed/replaced) so they don't linger.
  4. Creates or updates each MyDaoDun agent, pinned to this machine's runtime for the
     agent's provider (Claude or Codex), and assigns its skill set.

Constants (workspace + server) are MyDaoDun project values, not secrets. MULTICA_BIN and
MULTICA_DESIGN_SKILLS_DIR are machine-specific: set them in the environment.
"""
import json, os, shutil, socket, subprocess, sys, time
from pathlib import Path

# --- project constants ---------------------------------------------------
SERVER_URL = "https://multica.siki.moe"
WORKSPACE_ID = "0b5030ce-e492-4e6a-a380-83a4c724e6d2"   # MyDaoDun workspace
COCOS_SKILL = "cocos-creator-dev"
DESIGN_PREFIX = "gd-"                                   # game-design skill suite
CLAUDE_MODEL = "claude-opus-4-8"
VISIBILITY = "workspace"

# Source dir for the gd-* game-design skills (machine-specific; only needed when
# running --import-design-skills). The skills live in the Innosense project.
DESIGN_SKILLS_SRC = Path(os.environ.get(
    "MULTICA_DESIGN_SKILLS_DIR",
    r"E:\Perforce\DESKTOP-GKK8GOB_5968\Innosense\.claude\skills"))

# Each developer gets their OWN set of agents in the shared MyDaoDun workspace, named
# "<handle>'s <suffix>". The handle is derived from the Multica login (or
# MULTICA_AGENT_HANDLE), so every dev runs the same `sync.py` and provisions their own
# set without touching anyone else's.
#   provider : which local runtime to pin to (claude / codex).
#   model    : agent model id, or None to use the runtime default (codex rejects --model).
#   add_dir  : pass Claude Code's --add-dir to bind the project dir (Codex rejects it).
#   skills   : which skill groups to assign — "cocos" and/or "design" (all gd-*).
ROLES = [
    {"key": "design", "suffix": "Game Design Claude", "instr": "game-design-instructions.md",
     "provider": "claude", "model": CLAUDE_MODEL, "add_dir": True, "skills": ("cocos", "design")},
    {"key": "dev",    "suffix": "Game Dev Claude",    "instr": "game-dev-instructions.md",
     "provider": "claude", "model": CLAUDE_MODEL, "add_dir": True, "skills": ("cocos",)},
    {"key": "art",    "suffix": "Art Codex",          "instr": "art-instructions.md",
     "provider": "codex",  "model": None,         "add_dir": False, "skills": ("cocos",)},
    {"key": "review", "suffix": "Code Review Claude", "instr": "code-review-instructions.md",
     "provider": "claude", "model": CLAUDE_MODEL, "add_dir": True, "skills": ("cocos",)},
]
# Agents from earlier iterations to archive on sight (idempotent: skipped if absent).
LEGACY_AGENT_NAMES = ["MyDaoDun Dev"]

SKILL_DIR = Path(__file__).resolve().parent                 # .../.claude/skills/multica-agent
SKILLS_ROOT = SKILL_DIR.parent                              # .../.claude/skills
PROJECT_ROOT = SKILLS_ROOT.parent.parent                    # E:\MyDaoDun
COCOS_SKILL_DIR = SKILLS_ROOT / COCOS_SKILL

BIN = os.environ.get("MULTICA_BIN") or shutil.which("multica") \
    or r"C:\Users\ADMIN\.multica\bin\multica.exe"

ENV = dict(os.environ)
ENV["MULTICA_SERVER_URL"] = os.environ.get("MULTICA_SERVER_URL", SERVER_URL)
ENV["MULTICA_WORKSPACE_ID"] = os.environ.get("MULTICA_WORKSPACE_ID", WORKSPACE_ID)
ENV.pop("MULTICA_TOKEN", None)   # stale env token breaks auth; CLI uses ~/.multica/config.json


def norm(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def mc(args, check=True, capture=True):
    r = subprocess.run([BIN, *args], env=ENV, capture_output=capture,
                       text=True, encoding="utf-8")
    if check and r.returncode != 0:
        sys.exit(f"multica {' '.join(args[:3])} failed:\n{r.stdout}\n{r.stderr}")
    return r


def mc_json(args):
    return json.loads(mc(args).stdout)


def find_by_name(items, name):
    return next((it for it in items if it.get("name") == name), None)


def current_handle():
    """Short per-developer handle for naming agents.

    MULTICA_AGENT_HANDLE overrides; otherwise the first dot-segment of the Multica
    login username (e.g. 'yihao.liu' -> 'yihao'). `auth status` prints to stderr.
    """
    override = os.environ.get("MULTICA_AGENT_HANDLE")
    if override:
        return override.strip()
    r = mc(["auth", "status"], check=False)
    for line in (r.stdout + "\n" + r.stderr).splitlines():
        if line.strip().startswith("User:"):
            username = line.split(":", 1)[1].strip().split()[0]  # "yihao.liu (email)" -> "yihao.liu"
            return username.split(".")[0]
    sys.exit("Could not determine Multica user. Run: "
             f'"{BIN}" login --token mul_...  (or set MULTICA_AGENT_HANDLE)')


# --- daemon / runtime ----------------------------------------------------
def ensure_daemon():
    status = mc(["daemon", "status"], check=False).stdout
    if "running" not in status.lower():
        print("daemon: starting...")
        mc(["daemon", "start", "--device-name", socket.gethostname()], capture=False)
    else:
        print("daemon: already running")


def resolve_runtime(provider):
    """Online runtime id for `provider`, preferring this machine's device."""
    host = socket.gethostname().lower()
    for _ in range(10):
        runtimes = mc_json(["runtime", "list", "--output", "json"])
        same = [r for r in runtimes
                if r.get("provider") == provider and r.get("status") == "online"]
        local = [r for r in same if host in r.get("device_info", "").lower()]
        pick = (local or same)
        if pick:
            return pick[0]["id"]
        time.sleep(1)
    sys.exit(f"No online {provider} runtime found. Start the daemon: "
             f'"{BIN}" daemon start')


# --- skills --------------------------------------------------------------
def parse_skill_md(text):
    """Return (name, description, body) from a SKILL.md with YAML frontmatter."""
    text = norm(text)
    name = desc = ""
    body = text
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            fm, body = text[4:end], text[end + 5:].lstrip("\n")
            for line in fm.splitlines():
                if line.startswith("name:"):
                    name = line.split(":", 1)[1].strip()
                elif line.startswith("description:"):
                    desc = line.split(":", 1)[1].strip()
    return name, desc, body


def import_skill_dir(local_dir, skills_index):
    """Create/update a workspace skill from a local skill dir.

    Uploads SKILL.md as the skill content and every other file under the dir as a
    skill file (relative path preserved), pruning files that no longer exist locally.
    `skills_index` is the current `skill list` (to resolve create-vs-update by name).
    Returns (name, id).
    """
    local_dir = Path(local_dir)
    name, desc, body = parse_skill_md((local_dir / "SKILL.md").read_text(encoding="utf-8"))
    name = name or local_dir.name
    existing = find_by_name(skills_index, name)
    if existing:
        sid = existing["id"]
        mc(["skill", "update", sid, "--description", desc, "--content", body, "--output", "json"])
        action = "updated"
    else:
        sid = mc_json(["skill", "create", "--name", name, "--description", desc,
                       "--content", body, "--output", "json"])["id"]
        action = "created"

    local_files = {}
    for f in sorted(local_dir.rglob("*")):
        if f.is_file() and f.name != "SKILL.md":
            rel = f.relative_to(local_dir).as_posix()
            local_files[rel] = norm(f.read_text(encoding="utf-8", errors="replace"))
            mc(["skill", "files", "upsert", sid, "--path", rel,
                "--content", local_files[rel], "--output", "json"])
    for f in mc_json(["skill", "files", "list", sid, "--output", "json"]) or []:
        p = f.get("path", "")
        if p and p not in local_files:
            mc(["skill", "files", "delete", sid, "--path", p], check=False)
    print(f"skill: {action} {name} ({sid})  +{len(local_files)} files")
    return name, sid


def import_design_skills(skills_index):
    if not DESIGN_SKILLS_SRC.is_dir():
        sys.exit(f"design skills source not found: {DESIGN_SKILLS_SRC}\n"
                 "Set MULTICA_DESIGN_SKILLS_DIR to the dir containing the gd-* skills.")
    dirs = sorted(d for d in DESIGN_SKILLS_SRC.iterdir()
                  if d.is_dir() and d.name.startswith(DESIGN_PREFIX)
                  and (d / "SKILL.md").is_file())
    print(f"importing {len(dirs)} design skills from {DESIGN_SKILLS_SRC} ...")
    for d in dirs:
        import_skill_dir(d, skills_index)
        skills_index = mc_json(["skill", "list", "--output", "json"])  # refresh after create


# --- agents --------------------------------------------------------------
def archive_legacy(agents):
    for name in LEGACY_AGENT_NAMES:
        a = find_by_name(agents, name)
        if a:
            mc(["agent", "archive", a["id"], "--output", "json"], check=False)
            print(f"agent: archived legacy '{name}' ({a['id']})")


def render(instr_file, names):
    raw = norm((SKILL_DIR / instr_file).read_text(encoding="utf-8"))
    for key, val in names.items():
        raw = raw.replace("{{" + key.upper() + "_AGENT}}", val)
    return raw


def ensure_agent(role, name, description, names, runtime_id, agents):
    custom_args = json.dumps(["--add-dir", str(PROJECT_ROOT)] if role["add_dir"] else [])
    common = ["--description", description,
              "--runtime-id", runtime_id, "--visibility", VISIBILITY,
              "--instructions", render(role["instr"], names),
              "--custom-args", custom_args, "--output", "json"]
    if role["model"]:
        common = ["--model", role["model"], *common]
    existing = find_by_name(agents, name)
    if existing:
        aid = existing["id"]
        mc(["agent", "update", aid, "--name", name, *common])
        print(f"agent: updated '{name}' ({aid})")
    else:
        aid = mc_json(["agent", "create", "--name", name, *common])["id"]
        print(f"agent: created '{name}' ({aid})")
    return aid


def main():
    if not Path(BIN).exists() and not shutil.which("multica"):
        sys.exit(f"multica binary not found at {BIN}; set MULTICA_BIN env var.")
    if "--no-daemon" not in sys.argv:
        ensure_daemon()

    skills_index = mc_json(["skill", "list", "--output", "json"])
    _, cocos_id = import_skill_dir(COCOS_SKILL_DIR, skills_index)
    if "--import-design-skills" in sys.argv:
        skills_index = mc_json(["skill", "list", "--output", "json"])
        import_design_skills(skills_index)

    skills_index = mc_json(["skill", "list", "--output", "json"])
    design_ids = [s["id"] for s in skills_index if s["name"].startswith(DESIGN_PREFIX)]
    groups = {"cocos": [cocos_id], "design": design_ids}

    handle = current_handle()
    names = {r["key"]: f"{handle}'s {r['suffix']}" for r in ROLES}
    # NB: Multica caps agent description at 255 chars — keep these short.
    descriptions = {
        "design": ("Lead game designer for MyDaoDun. Designs concept/loop/systems/economy/"
                   "narrative/UX/art via the gd-* skill suite; delegates build work to the "
                   "Dev and Art agents and escalates high-impact choices to the human."),
        "dev": ("Codes the MyDaoDun Cocos Creator game. One feature per branch+PR; pulls "
                "art from the Art agent; hands off to the Code Review agent, never merges."),
        "art": ("Produces MyDaoDun art — images, audio, particle/animation effects. One "
                "deliverable per branch+PR; hands off to the Code Review agent, never merges."),
        "review": ("Reviews code and art for MyDaoDun. Gives detailed feedback, then "
                   "approves+merges the PR and marks the issue Done."),
    }
    print(f"handle: {handle}  agents: " + ", ".join(f"'{n}'" for n in names.values()))

    runtimes = {}  # provider -> runtime_id (resolve once per provider)
    agents = mc_json(["agent", "list", "--output", "json"])
    archive_legacy(agents)
    for role in ROLES:
        provider = role["provider"]
        if provider not in runtimes:
            runtimes[provider] = resolve_runtime(provider)
            print(f"runtime[{provider}]: {runtimes[provider]}")
        name = names[role["key"]]
        aid = ensure_agent(role, name, descriptions[role["key"]], names,
                           runtimes[provider], agents)
        skill_ids = [i for g in role["skills"] for i in groups[g]]
        mc(["agent", "skills", "set", aid, "--skill-ids", ",".join(skill_ids), "--output", "json"])
        print(f"  assigned {len(skill_ids)} skill(s) -> '{name}'")

    print("\nDONE. Manage at:", f"{SERVER_URL}/mydaodun")


if __name__ == "__main__":
    main()
