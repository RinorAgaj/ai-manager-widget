#!/usr/bin/env bash
# AI Manager - Claude Code status-line bridge (protocol v1).
#
# Claude Code runs this as its statusLine command and passes the documented
# status-line JSON on stdin (local metadata; no API tokens are consumed).
# 1. Record a small, bounded subset (rate_limits, context %, cost estimate,
#    session identity) to ../claude-usage/<session_id>.json via temp+rename,
#    so concurrent sessions never corrupt each other's file.
# 2. Run the user's ORIGINAL status-line command with the same stdin, so the
#    terminal output is unchanged. The original is stored beside this script
#    by AI Manager at install time and restored on uninstall.
# Failures in step 1 never affect step 2.
input=$(cat)
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
out_dir="$here/../claude-usage"
now="${EPOCHSECONDS:-$(date +%s)}"
jq_bin="${1:-jq}"
if command -v "$jq_bin" >/dev/null 2>&1 && [ -d "$out_dir" ]; then
  rec=$(printf '%s' "$input" | "$jq_bin" -c --arg now "$now" '{
      v: 1,
      observed_at: ($now | tonumber),
      session_id: (.session_id // null),
      transcript_path: (.transcript_path // null),
      cwd: (.workspace.current_dir // .cwd // null),
      version: (.version // null),
      model: (.model.id // null),
      rate_limits: (.rate_limits // null),
      context_used_percentage: (.context_window.used_percentage // null),
      cost_usd: (.cost.total_cost_usd // null)
    }' 2>/dev/null)
  if [[ $rec =~ \"session_id\":\"([0-9a-fA-F-]{8,64})\" ]]; then
    sid="${BASH_REMATCH[1]}"
    tmp="$out_dir/.$sid.$$.tmp"
    if printf '%s\n' "$rec" > "$tmp" 2>/dev/null; then
      mv -f "$tmp" "$out_dir/$sid.json" 2>/dev/null || rm -f "$tmp" 2>/dev/null
    fi
  fi
fi
orig_file="$here/claude_statusline_original.txt"
if [ -s "$orig_file" ]; then
  printf '%s' "$input" | bash -c "$(cat "$orig_file")"
fi
