#!/usr/bin/env bash
# Stage only the explicitly named pair. Do not expose scratch or touch the full release.
set -euo pipefail
test "${GITHUB_REF}" = refs/heads/main
python -m pip install --quiet "reportlab>=4.0,<5"
if [ ! -f /usr/share/fonts/truetype/nanum/NanumGothic.ttf ]; then
  sudo apt-get update -qq
  sudo apt-get install -y -qq fonts-nanum
fi
if [ "${KMA_MODEL_ONLY:-}" = true ]; then
  rc=0
  python scripts/model_only_report.py || rc=$?
  if [ "$rc" = 10 ]; then exit 0; fi
  if [ "$rc" != 0 ]; then exit "$rc"; fi
  pair=(data/rain_snow_ecmwf.pdf data/ecmwf_only_status.json)
elif [ "${KMA_ARCHIVE:-}" = true ]; then
  python scripts/limited_report.py
  dir="data/recovered/$(TZ=Asia/Seoul date -d "$KMA_SCHEDULED_ISSUE" +%Y%m%d%H)"
  pair=("$dir/forecast.pdf" "$dir/status.json")
else
  python scripts/limited_report.py
  pair=(data/rain_snow_provisional.pdf data/provisional_status.json)
fi
git config user.name 'github-actions[bot]'
git config user.email '41898282+github-actions[bot]@users.noreply.github.com'
for attempt in 1 2 3; do
  git fetch origin main
  work="$(mktemp -d)"
  git worktree add --detach "$work" FETCH_HEAD
  if [ "${KMA_ARCHIVE:-}" = true ]; then
    if [ -f "$work/$dir/status.json" ]; then
      python - "$work/$dir/status.json" "$dir/status.json" <<'PYTHON'
import json,sys
from pathlib import Path
prior,new=(json.loads(Path(f).read_text()) for f in sys.argv[1:])
if prior["regions_succeeded"]>new["regions_succeeded"]:
    raise ValueError("Refusing to downgrade an archived release")
PYTHON
    fi
  else
    rc=0
    python - "$work" <<'PY' || rc=$?
import json,os,sys
from pathlib import Path
root=Path(sys.argv[1])/"data"
issue=os.environ["KMA_SCHEDULED_ISSUE"]
model_only=os.getenv("KMA_MODEL_ONLY")=="true"
for name in ("alert_status.json","provisional_status.json","ecmwf_only_status.json"):
    path=root/name
    if path.exists():
        old=json.loads(path.read_text(encoding="utf8"))
        stamp=old["target_issue_at_kst" if name=="ecmwf_only_status.json" else "source_issue_at_kst"]
        if model_only and stamp==issue and old.get("integrity_checks_passed") is True:
            sys.exit(10)
        if stamp>issue or (name=="alert_status.json" and stamp==issue and old.get("checks_passed") is True):
            print("Preserving newer or already complete release")
            sys.exit(10)
PY
    if [ "$rc" = 10 ]; then exit 0; fi
    if [ "$rc" != 0 ]; then exit "$rc"; fi
  fi
  for name in "${pair[@]}"; do install -Dm644 "$name" "$work/$name"; done
  git -C "$work" add -- "${pair[@]}"
  if git -C "$work" diff --cached --quiet; then exit 0; fi
  git -C "$work" commit -m "Publish separate forecast report for $KMA_SCHEDULED_ISSUE"
  if git push origin "$(git -C "$work" rev-parse HEAD):refs/heads/main"; then exit 0; fi
  sleep 2
done
exit 1
