// The SHA-256 of every input of the ui/dist build. vite.config.ts writes it to
// ui/dist/source-digest.txt and tests/structure/static.test.mjs recomputes it,
// so a ui/src change that was not rebuilt into the committed ui/dist fails the
// static guard.
import {spawnSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {existsSync, readFileSync, readdirSync} from 'node:fs';
import {join, relative, sep} from 'node:path';

const INPUTS = ['src', 'public', 'index.html', 'source-digest.mjs', 'vite.config.ts', 'tsconfig.json', 'package.json', 'package-lock.json'];

function walked(root, path) {
  // Outside a Git checkout: hidden files such as .DS_Store are never build inputs.
  const full = join(root, path);
  try {
    return readdirSync(full, {withFileTypes: true})
      .filter(entry => !entry.name.startsWith('.'))
      .flatMap(entry => walked(root, join(path, entry.name)));
  } catch (error) {
    if (error.code === 'ENOTDIR') return [path];
    if (error.code === 'ENOENT') return [];
    throw error;
  }
}

// The inputs Git keeps: tracked files and untracked ones no ignore rule covers.
export function uiSourceFiles(root) {
  const git = spawnSync('git', ['ls-files', '-z', '--cached', '--others', '--exclude-standard', '--', ...INPUTS],
    {cwd: root, encoding: 'utf8'});
  const names = git.status === 0 && !git.error
    ? git.stdout.split('\0').filter(name => name && existsSync(join(root, name)))
    : INPUTS.flatMap(path => walked(root, path));
  return [...new Set(names.map(path => relative(root, join(root, path)).split(sep).join('/')))].sort();
}

export function uiSourceDigest(root) {
  const hash = createHash('sha256');
  for (const name of uiSourceFiles(root)) {
    hash.update(name).update('\0').update(readFileSync(join(root, name))).update('\0');
  }
  return hash.digest('hex');
}
