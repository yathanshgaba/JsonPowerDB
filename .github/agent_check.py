#!/usr/bin/env python3
"""Check tracked agent guidance and discover conservative package-script candidates."""
import argparse
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

SECTIONS = {'How To Run Locally': 'run', 'How To Test': 'test', 'How To Build': 'build'}
SNAPSHOT = re.compile(r'`(?:bun|npm|pnpm|yarn) run ([\w:.-]+)\s+#\s*([^`]+)`')
LINK = re.compile(r'(?<!!)\[[^\]\n]+\]\((<[^>]+>|[^\s)]+)(?:\s+["\'][^)]*["\'])?\)')
REFERENCE_DEF = re.compile(r'^\s{0,3}\[[^\]]+\]:\s*(<[^>]+>|\S+)')
PLACEHOLDER = re.compile(r'\b(?:placeholder|not implemented|no tests? specified|configure .+ as needed|todo|fixme)\b', re.I)
LOCKS = [('bun.lockb', 'bun'), ('bun.lock', 'bun'), ('pnpm-lock.yaml', 'pnpm'), ('yarn.lock', 'yarn'), ('package-lock.json', 'npm'), ('npm-shrinkwrap.json', 'npm')]
SAFE_TOOLS = {'eslint', 'tsc', 'vitest', 'jest', 'vite', 'next', 'astro', 'webpack', 'rollup', 'prettier', 'biome', 'tsup', 'vue-tsc', 'svelte-check'}


def category(name):
    if name in ('dev', 'start', 'preview'): return 'run'
    if name == 'build' or name.startswith('build:'): return 'build'
    if name in ('test', 'lint', 'typecheck', 'type-check', 'check') or name.startswith(('test:', 'lint:', 'typecheck:')): return 'test'
    return None


def tracked(root):
    try:
        result = subprocess.run(['git', '-C', str(root), 'ls-files', '-z', '--cached'], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except (OSError, subprocess.CalledProcessError) as e:
        raise ValueError('Cannot enumerate Git-tracked files: ' + str(e)) from e
    return [Path(p) for p in result.stdout.decode('utf-8', 'surrogateescape').split('\0') if p]


def agent_doc(path):
    parts = path.parts
    name = path.name
    return (name in ('AGENTS.md', 'AGENTS.override.md', 'CLAUDE.md', 'SKILL.md') or
            path.as_posix() == '.github/copilot-instructions.md' or
            len(parts) >= 3 and parts[:2] == ('.cursor', 'rules') and path.suffix in ('.md', '.mdc'))


def prose_lines(text):
    fence = None
    for number, line in enumerate(text.splitlines(), 1):
        match = re.match(r'^\s{0,3}(`{3,}|~{3,})(.*)$', line)
        if match:
            marker = match.group(1)
            if fence is None: fence = (marker[0], len(marker))
            elif marker[0] == fence[0] and len(marker) >= fence[1] and not match.group(2).strip(' \t'):
                fence = None
            continue
        if fence is None and not re.match(r'^(?: {4}|\t)', line):
            yield number, line


def local_target(raw):
    raw = raw.strip('<>')
    if not raw or raw.startswith(('#', '/', '~', '//')) or re.match(r'^[a-zA-Z][\w+.-]*:', raw): return None
    if any(ch in raw for ch in ('{', '}', '*', '$', '<', '>', '|', '\\')) or '...' in raw: return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    path = unquote(parsed.path)
    if not path or path.startswith('/') or re.search(r'(^|/)(?:example|examples?|path|your[-_].*|\.\.\.)(?:/|$)', path, re.I): return None
    return path


def check_links(root, paths):
    issues = []
    tracked_paths = set(paths)
    tracked_paths.update(parent for rel in paths for parent in rel.parents)
    for rel in paths:
        if not agent_doc(rel): continue
        full = root / rel
        try:
            if not full.is_file() or not full.resolve().is_relative_to(root): continue
            content = full.read_text(encoding='utf-8')
        except (OSError, UnicodeError):
            issues.append(f'{rel}: unable to read document'); continue
        for number, line in prose_lines(content):
            line = re.sub(r'(`+)(?!`)(.*?)\1', '', line)
            targets = [m.group(1) for m in LINK.finditer(line)]
            ref = REFERENCE_DEF.match(line)
            if ref: targets.append(ref.group(1))
            for raw in targets:
                path = local_target(raw)
                if path is None: continue
                dest = (full.parent / path).resolve()
                if not dest.is_relative_to(root): continue
                if dest.relative_to(root) not in tracked_paths or not dest.exists():
                    issues.append(f'{rel}:{number}: missing tracked local link {path}')
    return issues


def read_manifest(package):
    manifest = package / 'package.json'
    if not manifest.exists(): return None
    try:
        data = json.loads(manifest.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            raise ValueError('manifest must be an object')
        scripts = data.get('scripts', {})
        if not isinstance(scripts, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k,v in scripts.items()): raise ValueError('scripts must be an object of strings')
        return data
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as e:
        raise ValueError(f'{manifest}: invalid package manifest: {e}') from e


def check_snapshots(root, package, scripts):
    doc = root / 'AGENTS.md'
    if scripts is None or not doc.is_file(): return []
    issues = []
    active = None
    for number, line in prose_lines(doc.read_text(encoding='utf-8')):
        heading = re.match(r'^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$', line)
        if heading:
            title = heading.group(2)
            if len(heading.group(1)) <= 2: active = SECTIONS.get(title)
            continue
        if active is None: continue
        if re.search(r'No (?:local dev|test/lint/typecheck|build) script detected', line, re.I):
            if any(category(name) == active for name in scripts):
                issues.append(f'AGENTS.md:{number}: no-script placeholder is stale; {package.relative_to(root) / "package.json"} has {active} scripts')
        for match in SNAPSHOT.finditer(line):
            name, implementation = match.groups()
            if name not in scripts:
                issues.append(f'AGENTS.md:{number}: snapshot script {name!r} is missing from package.json')
            elif implementation.strip() != scripts[name].strip():
                issues.append(f'AGENTS.md:{number}: snapshot for {name!r} differs from package.json')
            elif category(name) in ('test', 'build') and PLACEHOLDER.search(scripts[name]):
                issues.append(f'AGENTS.md:{number}: advertised script {name!r} is a placeholder')
    return issues


def candidates(scripts):
    for name, implementation in sorted((scripts or {}).items()):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9:._-]*', name): continue
        if not category(name) or re.search(r'(?:watch|coverage|e2e|integration)', name, re.I): continue
        if PLACEHOLDER.search(implementation) or re.search(r'[;&|`$<>\n]', implementation): continue
        try: words = shlex.split(implementation)
        except ValueError: continue
        if not words or words[0] not in SAFE_TOOLS or any(w in ('--watch', '-w', '--update', '-u', '--fix', '--write') for w in words): continue
        if words[0] in ('vitest', 'jest') and not (('run' in words) or '--run' in words or '--runInBand' in words or words[0] == 'jest'): continue
        yield name


def manager(package, root, declared=None):
    if isinstance(declared, str):
        explicit = re.fullmatch(r'(bun|npm|pnpm|yarn)@[^\s@]+', declared)
        if explicit:
            return explicit.group(1)
    p = package
    while True:
        found = [mgr for lock, mgr in LOCKS if (p / lock).is_file()]
        if found: return found[0] if len(set(found)) == 1 else None
        if p == root: return None
        p = p.parent


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', nargs='?', choices=('check', 'commands'), default='check')
    parser.add_argument('--root', type=Path, default=Path.cwd(), help='Git repository root')
    parser.add_argument('--package', type=Path, default=Path('.'), help='package directory relative to root; root by default')
    parser.add_argument('--manager', choices=('bun', 'npm', 'pnpm', 'yarn'), help='override command discovery for a verified manager')
    args = parser.parse_args(argv)
    root = args.root.resolve()
    package = (root / args.package).resolve()
    if not package.is_relative_to(root) or not package.is_dir():
        parser.error('--package must be an existing directory inside --root')
    try:
        manifest = read_manifest(package)
        scripts = manifest.get('scripts', {}) if manifest is not None else None
        if args.action == 'commands':
            mgr = args.manager or manager(package, root, manifest.get('packageManager') if manifest else None)
            if scripts is None or mgr is None:
                print('No unambiguous package manager lockfile and manifest found; no commands suggested.')
                return 0
            for name in candidates(scripts): print(f'{mgr} run {name}')
            return 0
        paths = tracked(root)
        issues = check_links(root, paths) + (check_snapshots(root, package, scripts) if Path('AGENTS.md') in paths else [])
    except (ValueError, OSError, UnicodeError) as e:
        print(f'error: {e}', file=sys.stderr); return 2
    for issue in issues: print(issue)
    if not issues: print('Agent guidance checks passed.')
    return 1 if issues else 0


if __name__ == '__main__': sys.exit(main())
