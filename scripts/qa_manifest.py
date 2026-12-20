"""Local evidence only. Never query a deployment or copy environment variables."""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


def snapshot():
    with patch.dict(os.environ, {"PYTHON_DOTENV_DISABLED": "1"}, clear=True):
        from lib import flags, database
        defaults = {}
        local = {name: "off" for name in sorted(flags.KNOWN_FLAGS)}
        for name in ("diary_v2", "wellbeing", "memory", "billing", "privacy_cmds", "growth",
                     "image_router", "insights", "routine", "app_ui", "app_login", "apple_login"):
            local[name] = "on"
        for env, branch in [("local", ""), ("preview", "staging"), ("production", "main")]:
            os.environ.update(VERCEL_ENV=env, VERCEL_GIT_COMMIT_REF=branch)
            defaults[env] = {key: flags.mode(key) for key in sorted(flags.KNOWN_FLAGS)}
    repos = {}
    for name in ("kuswise_bot", "kuswise_app", "kuswise_site"):
        path = ROOT.parent / name
        repos[name] = dict(head=git(path, "rev-parse", "HEAD"),
                           branch=git(path, "branch", "--show-current"),
                           dirty=bool(git(path, "status", "--porcelain")))
    marker = json.loads((ROOT / "public/app/kuswise-build.json").read_text())
    return dict(profile="local-qa", schema=database.SCHEMA_VERSION, repos=repos,
                export_source=marker["source"], export_tree=git(ROOT, "rev-parse", "HEAD:public/app"),
                source_matches_head=marker["source"] == repos["kuswise_app"]["head"],
                defaults_without_FEATURES=defaults, smoke_flags=local,
                overrides={"empty": "all off", "e2e_ledger": {"quota_ledger": "on"},
                           "e2e_age": [{"age_check": "on"}, {"age_check": "off", "teen_mode": "on"}],
                           "e2e_retention": {"trial_key": "ephemeral for marker cases only"},
                           "e2e_load": {"quota_ledger": "on"},
                           "qa_teen_web": {"teen_mode": "on", "quota_ledger": "on"},
                           "e2e_history": {"QA_HISTORY_MONITOR": "1"}},
                verified_deployment_flags=None,
                previous_verified_bundle=None, decision="NO-GO")


if __name__ == "__main__":
    print(json.dumps(snapshot(), indent=2))
