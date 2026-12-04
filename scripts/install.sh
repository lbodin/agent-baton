#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SOURCE_BIN="$REPO_ROOT/bin/baton"
SOURCE_SKILL="$REPO_ROOT/skills/baton-coordinator"
TARGET_DIR="${BATON_INSTALL_DIR:-$HOME/.local/bin}"
INSTALL_SKILL=0

for arg in "$@"; do
  case "$arg" in
    --with-skill)
      INSTALL_SKILL=1
      ;;
    -h|--help)
      echo "Usage: $0 [--with-skill]"
      echo "  Installs ~/.local/bin/baton and ~/.local/bin/git-baton symlinks."
      echo "  --with-skill  Also symlink skills/baton-coordinator into detected local agent skill dirs"
      echo "                (~/.claude/skills, ~/.codex/skills, ~/.gemini/antigravity/skills)."
      exit 0
      ;;
    *)
      echo "Unknown argument: $arg (use --help)" >&2
      exit 2
      ;;
  esac
done

if [[ ! -x "$SOURCE_BIN" ]]; then
  chmod +x "$SOURCE_BIN"
fi

mkdir -p "$TARGET_DIR"
ln -sf "$SOURCE_BIN" "$TARGET_DIR/baton"
ln -sf "$SOURCE_BIN" "$TARGET_DIR/git-baton"

echo "Installed CLI symlinks:"
echo "  $TARGET_DIR/baton -> $SOURCE_BIN"
echo "  $TARGET_DIR/git-baton -> $SOURCE_BIN"

if [[ "$INSTALL_SKILL" -eq 1 ]]; then
  echo ""
  echo "Installing machine-local baton-coordinator skill:"
  installed_any=0
  for base in "$HOME/.claude" "$HOME/.codex" "$HOME/.gemini/antigravity"; do
    if [[ -d "$base" ]]; then
      mkdir -p "$base/skills"
      ln -sfn "$SOURCE_SKILL" "$base/skills/baton-coordinator"
      echo "  $base/skills/baton-coordinator -> $SOURCE_SKILL"
      installed_any=1
    fi
  done
  if [[ "$installed_any" -eq 0 ]]; then
    echo "  No existing ~/.claude, ~/.codex, or ~/.gemini/antigravity directories found."
    echo "  Symlink manually: ln -sfn \"$SOURCE_SKILL\" <your-agent-skills-dir>/baton-coordinator"
  fi
fi

case ":$PATH:" in
  *":$TARGET_DIR:"*)
    echo "PATH check: OK ($TARGET_DIR is on PATH)"
    ;;
  *)
    echo ""
    echo "WARNING: $TARGET_DIR is not currently on PATH."
    echo "Add this line to ~/.zshenv (recommended so non-interactive agent shells also see baton):"
    echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
    ;;
esac
