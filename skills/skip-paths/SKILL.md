---
name: skip-paths
description: List, add, or remove a project's MemVane skipPaths. Use for "MemVane 제외 경로 보여줘", "빌드 폴더는 위키에서 제외해줘", and requests to restore an excluded path.
---

# MemVane skip paths

1. Identify the requested project root. For a linked worktree, use its own project settings when it has them. Ask which checkout the user means if both the main and worktree settings are plausible. A linked worktree also inherits the main exclusions.
2. Read the project's existing regular `.memvane/settings.json`. Report the current array, or an empty array when the key is absent. If the file is missing, invalid, or a symlink, report the issue without writing.
3. On an explicit add or remove request, apply only the named changes. Keep the other keys and unrelated paths. Use repository-relative paths with forward slashes. Use a directory name to exclude a path component throughout the tree. Use a relative path for a specific location. Preserve existing patterns unless the user asks to remove them.
4. Re-read the edited JSON and report the resulting paths. The next MemVane sync updates wiki generation and recall visibility. If the user asks for immediate reconciliation, use the MemVane update skill for the same checkout and report that the sync was queued.
