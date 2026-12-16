---
name: skip-paths
description: List, add, or remove a project's MemVane skipPaths. Use for "MemVane 제외 경로 보여줘", "빌드 폴더는 위키에서 제외해줘", and requests to exclude or restore a file or directory.
---

# MemVane skip paths

1. Identify the requested project root. For a linked worktree, use its own project settings when it has them. Ask which checkout the user means if both the main and worktree settings are plausible. A linked worktree also inherits the main exclusions.
2. Read the project's existing regular `.memvane/settings.json`. Report the current array, or an empty array when the key is absent. If the file is missing, invalid, or a symlink, report the issue without writing.
3. On an explicit add or remove request, change only the named patterns. Keep other keys and preserve the order of unrelated entries. Use Git ignore patterns relative to the project root. Use `build/` for directories named `build` at any depth and `/docs/draft.md` for one file. Escape glob metacharacters when the user gives a literal name. A later `!` rule can include a path when its parent directories are included. Do not write unsupported syntax such as embedded consecutive stars, POSIX character classes, descending ranges, or escaped path separators.
4. Re-read the edited JSON and report the resulting patterns. The rules apply to wiki generation and new edit captures. Recall immediately hides existing cards that cite an excluded source and keeps their files on disk. An extraction that an exclusion kept from being written stays the result of that source revision: removing the exclusion does not write it, and the card returns with the source's next edit or an explicit manual recompile. When another source of a shared card that also cites it is deleted, the source is extracted once more to update that shared card. The next MemVane sync updates the published index. If the user asks for immediate reconciliation, use the MemVane update skill for the same checkout and report that the sync was queued.
