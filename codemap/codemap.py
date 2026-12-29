#!/usr/bin/env python3
"""Draw an interactive map of any codebase as one self-contained HTML page.

    python3 codemap.py                      map the current folder
    python3 codemap.py ~/code/my-app        map a folder on this computer
    python3 codemap.py owner/repo           map a GitHub repository
    python3 codemap.py . -o map.html --open

Needs Python 3.9+ and nothing else (plus git, to map a GitHub repository).
It only reads your code. The page holds file names, line counts and links, never the code itself.
"""
import argparse, ast, json, os, posixpath, re, subprocess, sys, tempfile, warnings, webbrowser
from pathlib import Path

JS = {'.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs', '.mts', '.cts', '.vue', '.svelte'}
C = {'.c', '.h', '.cc', '.cpp', '.cxx', '.hpp', '.hh', '.ino', '.m', '.mm'}
JVM = {'.java', '.kt', '.scala'}
CODE = JS | C | JVM | {'.py', '.sol', '.go', '.rs', '.rb', '.gd', '.tf', '.cs', '.swift', '.php', '.dart', '.r',
                       '.sh', '.sql', '.css', '.scss', '.html', '.lua', '.ex', '.exs', '.hs', '.jl', '.zig'}
OTHER = {'.md', '.mdx', '.json', '.yaml', '.yml', '.toml', '.txt', '.xml', '.ini', '.cfg', '.hcl', '.tfvars', '.mmd',
         '.ipynb', '.tscn', '.tres', '.gradle', '.graphql', '.proto', '.prisma', '.tpl', '.qml'}
SKIP_DIRS = {'.git', 'node_modules', 'dist', 'build', '.next', 'out', 'target', 'vendor', '__pycache__', '.venv',
             'venv', 'coverage', '.idea', '.vscode', '.cache', '.terraform'}
LOCKS = {'package-lock.json', 'pnpm-lock.yaml', 'yarn.lock', 'uv.lock', 'poetry.lock', 'cargo.lock', 'go.sum',
         'composer.lock'}
TEST = re.compile(r'(^|/)(tests?|__tests__|specs?|e2e|__mocks__|testing)/|(^|/)test_[^/]*$|(^|/)conftest\.py$'
                  r'|[._-](test|spec)\.\w+$|_test\.\w+$|\.t\.sol$|Tests?\.(java|kt|cs)$')


def list_files(root):
    """Files git knows about (respecting .gitignore), or every file outside the usual build folders."""
    try:
        out = subprocess.run(['git', '-C', str(root), 'ls-files', '-z', '-co', '--exclude-standard'],
                             capture_output=True, check=True).stdout
        names = [n for n in out.decode('utf-8', 'surrogateescape').split('\0') if n]
    except (OSError, subprocess.CalledProcessError):
        names = []
        for folder, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            names += [(Path(folder) / f).relative_to(root).as_posix() for f in files]
    for n in sorted(set(names)):
        parts = n.split('/')
        if SKIP_DIRS & set(parts[:-1]) or parts[-1].lower() in LOCKS or '.min.' in parts[-1]:
            continue
        p = root / n
        if p.suffix.lower() in CODE | OTHER and p.is_file() and not p.is_symlink() and p.stat().st_size < 2_000_000:
            yield n


def loose_json(text):
    """JSON with comments and trailing commas, as tsconfig files allow."""
    text = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', lambda m: m[1] or '', text, flags=re.S)
    try:
        return json.loads(re.sub(r',(\s*[}\]])', r'\1', text))
    except ValueError:
        return {}


def strings_in(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from strings_in(v)


class Resolver:
    """Turns the text of an import into the file it points at. Every method returns (files, outside_package)."""

    def __init__(self, text):
        self.text, self.files = text, set(text)
        self.dirs, self.by_name = {}, {}
        for f in text:
            self.dirs.setdefault(posixpath.dirname(f), []).append(f)
            self.by_name.setdefault(posixpath.basename(f), []).append(f)
        self.packages, self.aliases, self.remaps, self.gomods = {}, {}, {}, {}
        for f, t in text.items():
            d, name = posixpath.split(f)
            if name == 'package.json':
                p = loose_json(t)
                if isinstance(p, dict) and isinstance(p.get('name'), str):
                    self.packages[p['name']] = (d, p)
            elif re.fullmatch(r'[tj]sconfig[\w.]*\.json', name):
                o = loose_json(t)
                o = o.get('compilerOptions') if isinstance(o, dict) else None
                if isinstance(o, dict) and (isinstance(o.get('paths'), dict) or o.get('baseUrl')):
                    self.aliases.setdefault(d, []).append((self.join(d, o.get('baseUrl') or '.'), o.get('paths') or {}))
            elif name == 'remappings.txt':
                self.remaps[d] = [l.strip().split(':')[-1].split('=', 1) for l in t.splitlines() if '=' in l]
            elif name == 'go.mod' and (m := re.search(r'^module\s+(\S+)', t, re.M)):
                self.gomods[m[1]] = d

    @staticmethod
    def join(*parts):
        p = posixpath.normpath(posixpath.join(*parts))
        return '' if p == '.' else p

    @staticmethod
    def above(f):
        d = posixpath.dirname(f)
        while True:
            yield d
            if not d:
                return
            d = posixpath.dirname(d)

    # JavaScript and TypeScript
    def js_file(self, p):
        stem, ext = posixpath.splitext(p)
        tries = [p]
        if ext in ('.js', '.jsx', '.mjs', '.cjs'):      # "./x.js" often means x.ts
            tries += [stem + e for e in ('.ts', '.tsx', '.mts', '.cts')]
        tries += [p + e for e in ('.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs', '.d.ts', '.vue', '.svelte', '.json')]
        tries += [self.join(p, 'index' + e) for e in ('.ts', '.tsx', '.js', '.jsx', '.mjs')]
        return next((t for t in tries if t in self.files), None)

    def js(self, f, spec):
        spec = spec.split('?')[0]
        if spec.startswith('.'):
            hit = self.js_file(self.join(posixpath.dirname(f), spec))
            return ([hit] if hit else []), None
        for d in self.above(f):
            for base, paths in self.aliases.get(d, []):
                for pattern, targets in paths.items():
                    head, star, tail = pattern.partition('*')
                    if not (spec.startswith(head) and spec.endswith(tail) if star else spec == pattern):
                        continue
                    middle = spec[len(head):len(spec) - len(tail)] if star else ''
                    for t in targets:
                        if hit := self.js_file(self.join(base, t.replace('*', middle))):
                            return [hit], None
                if hit := self.js_file(self.join(base, spec)):
                    return [hit], None
        parts = spec.split('/')
        name = '/'.join(parts[:2 if spec.startswith('@') else 1])
        if name in self.packages:                       # another package in the same repository
            d, pkg = self.packages[name]
            sub = '/'.join(parts[2 if spec.startswith('@') else 1:])
            exports = pkg.get('exports')
            if isinstance(exports, dict) and any(k.startswith('.') for k in exports):
                exports = exports.get('./' + sub if sub else '.')
            tries = list(strings_in(exports)) if not sub or isinstance(pkg.get('exports'), dict) else []
            if not sub:
                tries += [pkg[k] for k in ('source', 'module', 'main', 'types') if isinstance(pkg.get(k), str)]
            tries += [sub, 'src/' + sub] if sub else ['src/index', 'index', 'src/main']
            for t in tries:                             # built files map back to their source
                for v in (t, re.sub(r'^(\./)?(dist|build|lib)/(src/)?', 'src/', t)):
                    if hit := self.js_file(self.join(d, re.sub(r'\.d\.ts$', '.ts', v))):
                        return [hit], None
        return [], name

    def scan_js(self, f, t):
        t = re.sub(r'/\*.*?\*/|^\s*//[^\n]*', '', t, flags=re.S | re.M)
        for m in re.finditer(r'''\b(?:import|export)\s+(?:type\s+)?[\w*{}\s,$]*?\bfrom\s*['"]([^'"\n]+)['"]'''
                             r'''|\bimport\s*['"]([^'"\n]+)['"]'''
                             r'''|\b(?:import|require)\s*\(\s*['"]([^'"\n]+)['"]''', t):
            yield self.js(f, m[1] or m[2] or m[3])

    # Python
    def py_module(self, bases, parts):
        for b in bases:
            p = self.join(b, *parts) if parts else b
            for t in (p + '.py', self.join(p, '__init__.py')):
                if t in self.files:
                    return t

    def scan_py(self, f, t):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('ignore')
                tree = ast.parse(t)
        except (SyntaxError, ValueError, RecursionError):
            return
        bases = [b for d in self.above(f) for b in (d, self.join(d, 'src'))]
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    hit = self.py_module(bases, a.name.split('.'))
                    yield ([hit], None) if hit and hit != f else ([], a.name.split('.')[0])
            elif isinstance(n, ast.ImportFrom):
                parts = n.module.split('.') if n.module else []
                where = bases
                if n.level:
                    d = posixpath.dirname(f)
                    for _ in range(n.level - 1):
                        d = posixpath.dirname(d)
                    where = [d]
                hits, whole = set(), False
                for a in n.names:                       # "from pkg import thing": a module, or a name inside one
                    sub = self.py_module(where, parts + [a.name])
                    if sub:
                        hits.add(sub)
                    else:
                        whole = True
                if whole and (m := self.py_module(where, parts)):
                    hits.add(m)
                hits.discard(f)
                yield (sorted(hits), None if hits or n.level else parts[0])

    # Everything else
    def near(self, f, spec):
        """A path relative to this file, else the only file in the project that ends with that path."""
        p = self.join(posixpath.dirname(f), spec)
        if p in self.files:
            return [p]
        ends = [x for x in self.by_name.get(posixpath.basename(spec), []) if ('/' + x).endswith('/' + spec)]
        return ends if len(ends) == 1 else []

    def scan_sol(self, f, t):
        t = re.sub(r'/\*.*?\*/|//[^\n]*', '', t, flags=re.S)
        for m in re.finditer(r'''\bimport\s+(?:[^;'"]*?\bfrom\s*)?['"]([^'"]+)['"]''', t):
            spec, hits = m[1], []
            if spec.startswith('.'):
                hits = [p for p in [self.join(posixpath.dirname(f), spec)] if p in self.files]
            else:
                for d in self.above(f):
                    tries = [self.join(d, to + spec[len(a):]) for a, to in self.remaps.get(d, []) if spec.startswith(a)]
                    hits = [p for p in tries + [self.join(d, spec)] if p in self.files][:1]
                    if hits:
                        break
            yield hits, None if hits or spec.startswith('.') else spec.split('/')[0]

    def scan_c(self, f, t):
        for m in re.finditer(r'^\s*#\s*(?:include|import)\s*([<"])([^>"]+)[>"]', t, re.M):
            hits = self.near(f, m[2])
            yield hits, None if hits else m[2]

    def scan_jvm(self, f, t):
        for m in re.finditer(r'^\s*import\s+(?:static\s+)?([\w.]+)', t, re.M):
            parts, hits = m[1].split('.'), []
            for n in (len(parts), len(parts) - 1):      # the last part can be a method of the class
                for e in JVM:
                    path = '/'.join(parts[:n]) + e
                    hits += [x for x in self.by_name.get(posixpath.basename(path), []) if ('/' + x).endswith('/' + path)]
                if hits:
                    break
            yield hits[:1], None if hits else '.'.join(parts[:2])

    def scan_go(self, f, t):
        for block in re.finditer(r'^import\s*(?:\((.*?)\)|[\w.]*\s*("[^"]+"))', t, re.S | re.M):
            for spec in re.findall(r'"([^"]+)"', block[1] or block[2]):
                for mod, d in self.gomods.items():
                    if spec == mod or spec.startswith(mod + '/'):
                        folder = self.join(d, spec[len(mod) + 1:])
                        yield [x for x in self.dirs.get(folder, []) if x.endswith('.go') and not x.endswith('_test.go')], None
                        break
                else:
                    yield [], spec

    def scan_rs(self, f, t):
        d, name = posixpath.split(f)
        inside = d if name in ('mod.rs', 'lib.rs', 'main.rs') else self.join(d, name[:-3])
        for m in re.finditer(r'^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+(\w+)\s*;', t, re.M):
            yield [p for p in (self.join(inside, m[1] + '.rs'), self.join(inside, m[1], 'mod.rs')) if p in self.files][:1], None
        crate = next((a for a in self.above(f) if {self.join(a, 'lib.rs'), self.join(a, 'main.rs')} & self.files), d)
        for m in re.finditer(r'\buse\s+(\w+)((?:::\w+)*)', t):
            if m[1] in ('crate', 'super', 'self'):
                base = {'crate': crate, 'self': inside, 'super': posixpath.dirname(inside)}[m[1]]
                parts = [x for x in m[2].split('::') if x]
                for n in range(len(parts), 0, -1):
                    p = self.join(base, *parts[:n])
                    hits = [x for x in (p + '.rs', self.join(p, 'mod.rs')) if x in self.files]
                    if hits:
                        yield hits, None
                        break
            elif m[2]:
                yield [], m[1]

    def scan_gd(self, f, t):
        root = next((a for a in self.above(f) if any(self.join(a, 'project.godot') == g for g in self.godot)), '')
        for m in re.finditer(r'"res://([^"]+)"', t):
            p = self.join(root, m[1])
            yield ([p] if p in self.files else []), None

    def scan_tf(self, f, t):
        for m in re.finditer(r'^\s*source\s*=\s*"([^"]+)"', t, re.M):
            if m[1].startswith('.'):
                here = [x for x in self.dirs.get(self.join(posixpath.dirname(f), m[1]), []) if x.endswith('.tf')]
                yield [x for x in here if x.endswith('/main.tf')] or here[:1], None
            else:
                yield [], m[1]

    def scan_paths(self, f, t):
        """Ruby, CSS and HTML, which name other files by path."""
        for m in re.finditer(r'''\brequire_relative\s*\(?\s*['"]([^'"]+)|@(?:import|use|forward)\s+(?:url\()?['"]?([^'")\s;]+)'''
                             r'''|<(?:script|link)\b[^>]*?\b(?:src|href)=["']([^"']+)''', t):
            p = self.join(posixpath.dirname(f), (m[1] or m[2] or m[3]).split('?')[0])
            d, name = posixpath.split(p)
            tries = [p, p + '.rb', p + '.css', p + '.scss', self.join(d, '_' + name + '.scss')]
            yield [x for x in tries if x in self.files][:1], None

    def scan(self, f):
        e, t = posixpath.splitext(f)[1].lower(), self.text[f]
        how = (self.scan_js if e in JS else self.scan_c if e in C else self.scan_jvm if e in JVM else
               {'.py': self.scan_py, '.sol': self.scan_sol, '.go': self.scan_go, '.rs': self.scan_rs,
                '.gd': self.scan_gd, '.tscn': self.scan_gd, '.tf': self.scan_tf, '.rb': self.scan_paths,
                '.css': self.scan_paths, '.scss': self.scan_paths, '.html': self.scan_paths}.get(e))
        return how(f, t) if how else ()


def build(root, name):
    text = {f: (root / f).read_text('utf-8', 'replace') for f in list_files(root)}
    for extra in root.rglob('go.mod'):                  # no extension, so not listed as a file
        if not SKIP_DIRS & set(extra.relative_to(root).parts):
            text[extra.relative_to(root).as_posix()] = extra.read_text('utf-8', 'replace')
    r = Resolver(text)
    r.godot = {p.relative_to(root).as_posix() for p in root.rglob('project.godot')}
    names = list(text)
    at = {f: i for i, f in enumerate(names)}
    files, links = [], []
    for f in names:
        hits, outside = set(), set()
        for found, package in r.scan(f):
            hits.update(found)
            if package:
                outside.add(package)
        hits.discard(f)
        links += [[at[f], at[h]] for h in sorted(hits)]
        kind = 2 if TEST.search(f) else 0 if posixpath.splitext(f)[1].lower() in CODE else 1
        files.append([f, len(text[f].splitlines()), kind, sorted(outside)])
    return {'name': name, 'files': files, 'links': links}


def main():
    ap = argparse.ArgumentParser(description='Draw an interactive map of a codebase as one HTML page.')
    ap.add_argument('source', nargs='?', default='.', help='a folder, owner/repo on GitHub, or a git address')
    ap.add_argument('-o', '--output', help='where to write the page (default: <name>-map.html)')
    ap.add_argument('--open', action='store_true', help='open the page in your browser')
    a = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(a.source).expanduser()
        if root.is_dir():
            root = root.resolve()
            name = root.name
        else:
            url = f'https://github.com/{a.source}' if re.fullmatch(r'[\w.-]+/[\w.-]+', a.source) else a.source
            if not re.match(r'(https://|ssh://|git@)', url):
                sys.exit(f'No folder at {a.source}, and it does not look like owner/repo or a git address.')
            name = re.sub(r'\.git$', '', url.rstrip('/').rsplit('/', 1)[-1])
            root = Path(tmp) / 'repo'
            print(f'Downloading {url}')
            try:
                subprocess.run(['git', 'clone', '-q', '--depth', '1', '--', url, str(root)], check=True,
                               env={**os.environ, 'GIT_LFS_SKIP_SMUDGE': '1'})
            except FileNotFoundError:
                sys.exit('Mapping a remote repository needs git installed.')
            except subprocess.CalledProcessError:
                sys.exit('Could not download that repository. Check the name, and that you have access to it.')
        data = build(root, name)
    if not data['files']:
        sys.exit('Found no source files there.')
    out = Path(a.output or f'{name}-map.html').expanduser().resolve()
    blob = json.dumps(data, separators=(',', ':')).replace('<', '\\u003c')
    title = name.replace('&', '&amp;').replace('<', '&lt;')
    out.write_text(PAGE.replace('__TITLE__', title).replace('__DATA__', blob), 'utf-8')
    print(f"Mapped {len(data['files'])} files and {len(data['links'])} links: {out}")
    if a.open:
        webbrowser.open(out.as_uri())


PAGE = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__ code map</title>
<meta name="claude:search" content="An interactive map of a codebase, also called a dependency graph or treemap. Every file is a block inside its folder, sized by its length and shaded by how many files import it. Select a file to draw lines to what it imports and what imports it, search by name, open folders and see what a change could affect.">
<style>
:root{color-scheme:light dark;--bg:light-dark(#fff,#0f1217);--ink:light-dark(#10131a,#eceef2);--mid:light-dark(#575c66,#a3a9b5);--line:light-dark(#c9ccd2,#3a404b);--out:light-dark(#0b4f8a,#6db3f2);--in:light-dark(#c1121f,#ff7a80);
--f0:light-dark(#f1f2f4,#1b2028);--f1:light-dark(#dcdfe4,#2b323d);--f2:light-dark(#b9bec7,#434c5a);--f3:light-dark(#5f6672,#a9b1be);--f4:light-dark(#1d222c,#f1f3f6)}
:root[data-theme=light]{color-scheme:light}:root[data-theme=dark]{color-scheme:dark}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 Literata,Charter,Georgia,serif;overflow-x:clip}
header,main{max-width:1600px;margin:auto;padding:0 max(2.5vw,16px)}
header{padding-top:20px;padding-bottom:14px;display:grid;grid-template-columns:minmax(0,1fr) minmax(0,380px);gap:12px 28px;align-items:end}
h1{font-size:clamp(1.7rem,3.4vw,2.4rem);line-height:1.05;margin:0 0 6px;overflow-wrap:anywhere}
h2{font-size:1.4rem;line-height:1.15;margin:0 0 4px;overflow-wrap:anywhere}
h3{font-size:1rem;margin:22px 0 4px}
p{margin:0}.mid{color:var(--mid);font-size:.9rem}
button,input{font:inherit;color:inherit}
button{cursor:pointer;background:none;border:0}
:focus-visible{outline:3px solid var(--out);outline-offset:2px}
.find{position:relative}
#q{width:100%;height:44px;padding:0 12px;background:var(--bg);border:1px solid var(--ink);border-radius:0}
#hits{position:absolute;inset:44px 0 auto;z-index:3;max-height:320px;overflow:auto;background:var(--bg);border:1px solid var(--ink);border-top:0}
#hits:empty{display:none}
.tools{grid-column:1/-1;display:flex;flex-wrap:wrap;gap:4px 24px;align-items:center;justify-content:space-between;border-top:1px solid var(--ink);padding-top:6px}
#path button{min-height:44px;padding:0 4px;text-decoration:underline;text-underline-offset:.2em}
#path span{padding:0 4px;font-weight:600}
.tools label{display:inline-flex;gap:8px;align-items:center;min-height:44px;margin-left:20px}
.tools input{width:20px;height:20px;accent-color:var(--ink)}
main{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,320px);gap:28px;padding-bottom:20px}
#map{display:block;width:100%;height:max(440px,calc(100vh - 210px));user-select:none;-webkit-user-select:none}
#map text{font:12px Literata,Charter,Georgia,serif;fill:var(--ink);pointer-events:none}
.d>rect{fill:var(--bg);stroke:var(--mid);cursor:pointer}.d>text{font-weight:600}
.f>rect{cursor:pointer;stroke:transparent;stroke-width:2}
.s0>rect{fill:var(--f0)}.s1>rect{fill:var(--f1)}.s2>rect{fill:var(--f2)}.s3>rect{fill:var(--f3)}.s4>rect{fill:var(--f4)}
#map .s3>text,#map .s4>text{fill:var(--bg)}
g:hover>rect{stroke:var(--ink)}
.pick .f{opacity:.28}.pick .f.on{opacity:1}
.f.o>rect{stroke:var(--out)}.f.i>rect{stroke:var(--in)}
#map .me>rect{stroke:var(--ink);stroke-width:4}
#lines{pointer-events:none;fill:none}
.lo{stroke:var(--out)}.li{stroke:var(--in)}.la{stroke:var(--ink);opacity:.5}
aside{height:max(440px,calc(100vh - 210px));overflow:auto;padding-right:4px}
aside ul{list-style:none;margin:0;padding:0}
.row{display:flex;gap:12px;justify-content:space-between;width:100%;min-height:44px;padding:5px 0;text-align:left;border-top:1px solid var(--line);align-items:center}
#hits .row{padding:5px 12px}
.row:hover,.row:focus-visible{background:var(--f0)}
.row b{font-weight:600;overflow-wrap:anywhere;display:block;line-height:1.25}
.row small{color:var(--mid);overflow-wrap:anywhere;display:block;font-size:.82rem;line-height:1.25}
.row em{font-style:normal;white-space:nowrap}
.o-h{color:var(--out)}.i-h{color:var(--in)}
.act{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}
.act button{min-height:44px;padding:0 14px;border:1px solid var(--ink)}
.act button:hover,.act [aria-pressed=true]{background:var(--ink);color:var(--bg)}
.key{display:flex;height:16px;margin:8px 0 4px}.key i{flex:1}
@media(max-width:860px){header,main{grid-template-columns:minmax(0,1fr)}.tools label{margin:0 20px 0 0}#map{height:64vh;min-height:400px}aside{height:auto}}
</style>
</head>
<body>
<header>
  <div><h1 id="name"></h1><p class="mid" id="sum"></p></div>
  <div class="find"><input id="q" type="search" placeholder="Find a file (press /)" aria-label="Find a file" autocomplete="off"><div id="hits"></div></div>
  <div class="tools"><nav id="path" aria-label="Open folder"></nav>
    <div><label><input type="checkbox" id="tests">Tests</label><label><input type="checkbox" id="docs">Docs and config</label></div></div>
</header>
<main>
  <svg id="map" role="group" aria-label="Map of files. The search box and the lists beside it reach the same files."></svg>
  <aside id="side" aria-live="polite"></aside>
</main>
<script id="data" type="application/json">__DATA__</script>
<script>
{
const $ = i => document.getElementById(i), D = JSON.parse($('data').textContent);
const esc = s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const num = (n, one) => `${n.toLocaleString()} ${one}${n === 1 ? '' : 's'}`;
const F = D.files.map(([path, lines, kind, ext], id) => ({id, path, lines, kind, ext, name: path.split('/').pop(), dir: path.split('/').slice(0, -1).join('/')}));
const total = F.length;
let shown = [], out = [], inn = [], tree, dirs, box, open = '', sel = null, impact = false;

/* Files under a folder path ('' is everything) */
const under = d => d ? shown.filter(f => f.path.startsWith(d + '/')) : shown;

function filter() {
  shown = F.filter(f => f.kind === 0 || f.kind === 2 && $('tests').checked || f.kind === 1 && $('docs').checked);
  const ok = new Set(shown.map(f => f.id));
  out = F.map(() => []); inn = F.map(() => []);
  for (const [a, b] of D.links) if (ok.has(a) && ok.has(b)) { out[a].push(b); inn[b].push(a); }
  dirs = new Map(); tree = {path: '', name: D.name, kids: new Map(), files: [], w: 0}; dirs.set('', tree);
  for (const f of shown) {
    let n = tree, p = '';
    f.w = Math.pow(Math.max(f.lines, 12), .75); n.w += f.w;
    for (const part of f.dir ? f.dir.split('/') : []) {
      p = p ? p + '/' + part : part;
      if (!n.kids.has(p)) { const d = {path: p, name: part, kids: new Map(), files: [], w: 0}; n.kids.set(p, d); dirs.set(p, d); }
      n = n.kids.get(p); n.w += f.w;
    }
    n.files.push(f);
  }
  while (open && !dirs.has(open)) open = open.split('/').slice(0, -1).join('/');
  if (sel && (sel.file ? !ok.has(sel.file.id) : !dirs.has(sel.dir))) sel = null;
  $('sum').textContent = `${num(shown.length, 'file')}, ${num(shown.reduce((s, f) => s + f.lines, 0), 'line')}, ${num(out.reduce((s, l) => s + l.length, 0), 'import link')}`
    + (shown.length < total ? `. ${total - shown.length} more hidden.` : '');
}

/* A folder that holds only one folder is drawn as one box: apps/web/src */
function squash(d) { let name = d.name; while (!d.files.length && d.kids.size === 1) { d = [...d.kids.values()][0]; name += '/' + d.name; } return {d, name}; }

/* Squarified treemap */
function pack(items, x, y, w, h, put) {
  items = items.filter(i => i.w > 0).sort((a, b) => b.w - a.w);
  let sum = items.reduce((s, i) => s + i.w, 0), k = w * h / sum, at = 0;
  while (at < items.length && w > 0 && h > 0) {
    const side = Math.min(w, h); let row = [], s = 0, worst = Infinity;
    while (at + row.length < items.length) {
      const a = items[at + row.length].w * k, t = s + a, big = Math.max(...row.map(i => i.w * k), a);
      const r = Math.max(side * side * big / (t * t), t * t / (side * side * a));
      if (r > worst) break;
      worst = r; s = t; row.push(items[at + row.length]);
    }
    const thick = s / side; let p = 0;
    for (const i of row) { const len = i.w * k / thick; w >= h ? put(i, x, y + p, thick, len) : put(i, x + p, y, len, thick); p += len; }
    if (w >= h) { x += thick; w -= thick; } else { y += thick; h -= thick; }
    at += row.length;
  }
}
const fit = (s, w, c = 6.4) => { const n = Math.floor(w / c); return s.length <= n ? s : n < 4 ? '' : s.slice(0, n - 1) + '…'; };
const shade = n => n > 14 ? 4 : n > 6 ? 3 : n > 2 ? 2 : n ? 1 : 0;

function draw() {
  const W = $('map').clientWidth, H = $('map').clientHeight; if (!W || !H) return;
  box = new Map(); let s = '';
  const file = (f, x, y, w, h) => {
    box.set(f.id, [x, y, w, h]);
    s += `<g class="f s${shade(inn[f.id].length)}" data-f="${f.id}"><title>${esc(f.path)}\n${num(f.lines, 'line')}, imported by ${inn[f.id].length}</title><rect x="${x + 1.5}" y="${y + 1.5}" width="${Math.max(1, w - 3)}" height="${Math.max(1, h - 3)}"/>`
      + (h > 19 ? `<text x="${x + 6}" y="${y + 15}">${esc(fit(f.name, w - 10))}</text>` : '') + '</g>';
  };
  const inside = (d, x, y, w, h) => pack([...[...d.kids.values()].map(k => ({w: k.w, d: k})), ...d.files.map(f => ({w: f.w, f}))], x, y, w, h,
    (i, ...r) => i.f ? file(i.f, ...r) : folder(i.d, ...r));
  const folder = (d0, x, y, w, h) => {
    const {d, name} = squash(d0), head = w > 34 && h > 40 ? 20 : 3;
    box.set('/' + d.path, [x, y, w, h]);
    s += `<g class="d" data-d="${esc(d.path)}"><title>${esc(d.path)}</title><rect x="${x + 1.5}" y="${y + 1.5}" width="${Math.max(1, w - 3)}" height="${Math.max(1, h - 3)}"/>`
      + (head > 3 ? `<text x="${x + 7}" y="${y + 16}">${esc(fit(name, w - 12, 7.6))}</text>` : '') + '</g>';
    inside(d, x + 4, y + head, w - 8, h - head - 4);
  };
  inside(squash(dirs.get(open)).d, 0, 0, W, H);
  $('map').innerHTML = s + '<g id="lines"></g>';
  const parts = open.split('/').filter(Boolean);
  $('path').innerHTML = [D.name, ...parts].map((p, i) => i === parts.length ? `<span>${esc(p)}</span>` : `<button data-o="${esc(parts.slice(0, i).join('/'))}">${esc(p)}</button>`).join('/');
  mark();
}

const mid = b => [b[0] + b[2] / 2, b[1] + b[3] / 2];
function curve(a, b, cls, wide, fade = 1) {
  const [x, y] = mid(a), [u, v] = mid(b), dx = u - x, dy = v - y, len = Math.hypot(dx, dy) || 1, bend = Math.min(60, len * .18);
  return `<path class="${cls}" stroke-width="${wide}" opacity="${fade}" d="M${x} ${y}Q${(x + u) / 2 - dy / len * bend} ${(y + v) / 2 + dx / len * bend} ${u} ${v}"/><circle cx="${u}" cy="${v}" r="${wide + 2}" class="${cls}" opacity="${fade}" style="fill:currentColor;color:${cls === 'lo' ? 'var(--out)' : cls === 'li' ? 'var(--in)' : 'var(--ink)'}"/>`;
}
/* Every file that would feel a change: whatever imports these, and whatever imports those */
function reach(ids) { const seen = new Set(ids), todo = [...ids]; while (todo.length) for (const b of inn[todo.pop()]) if (!seen.has(b)) { seen.add(b); todo.push(b); } ids.forEach(i => seen.delete(i)); return seen; }

function links() {
  const mine = new Set(sel.file ? [sel.file.id] : under(sel.dir).map(f => f.id)), o = new Map(), i = new Map();
  for (const m of mine) {
    for (const b of out[m]) if (!mine.has(b)) o.set(b, [...(o.get(b) || []), m]);
    for (const a of inn[m]) if (!mine.has(a)) i.set(a, [...(i.get(a) || []), m]);
  }
  return {mine, o, i};
}

function mark() {
  const map = $('map'); let s = '';
  map.classList.toggle('pick', !!sel);
  map.querySelectorAll('.on,.me,.o,.i').forEach(e => e.classList.remove('on', 'me', 'o', 'i'));
  if (sel) {
    const {mine, o, i} = links(), far = impact ? reach([...mine]) : new Set(), many = o.size + i.size;
    const fade = many > 60 ? .35 : many > 20 ? .6 : .9, wide = many > 40 ? 1.25 : 2;
    map.querySelectorAll('.f').forEach(e => { const id = +e.dataset.f;
      if (mine.has(id)) e.classList.add('on', ...(sel.file ? ['me'] : []));
      else if (impact ? far.has(id) : i.has(id)) e.classList.add('on', 'i');
      else if (!impact && o.has(id)) e.classList.add('on', 'o'); });
    if (!sel.file) map.querySelectorAll('.d').forEach(e => e.dataset.d === sel.dir && e.classList.add('me'));
    if (!impact) {
      for (const [b, from] of o) for (const a of from) if (box.has(a) && box.has(b)) s += curve(box.get(a), box.get(b), 'lo', wide, fade);
      for (const [a, to] of i) for (const b of to) if (box.has(a) && box.has(b)) s += curve(box.get(a), box.get(b), 'li', wide, fade);
    }
  } else {
    /* Nothing selected: the busiest links between the folders on show */
    const sum = new Map(), group = f => box.has('/' + f.dir) ? '/' + f.dir : null;
    shown.forEach(f => { const a = group(f); if (a) out[f.id].forEach(t => { const b = group(F[t]); if (b && a !== b) { const k = a + '\n' + b; sum.set(k, (sum.get(k) || 0) + 1); } }); });
    [...sum].sort((a, b) => b[1] - a[1]).slice(0, 12).forEach(([k, n]) => { const [a, b] = k.split('\n'); s += curve(box.get(a), box.get(b), 'la', Math.min(9, 1.5 + Math.sqrt(n) / 2)); });
  }
  $('lines').innerHTML = s;
  side();
}

const row = (f, end = '') => `<li><button class="row" data-g="${f.id}"><span><b>${esc(f.name)}</b><small>${esc(f.dir)}</small></span><em class="mid">${end}</em></button></li>`;
const list = (title, cls, rows) => rows.length ? `<h3 class="${cls}">${title}</h3><ul>${rows.slice(0, 150).join('')}</ul>${rows.length > 150 ? `<p class="mid">And ${rows.length - 150} more.</p>` : ''}` : '';

/* Groups of files that import each other in a circle (Tarjan, without recursion) */
function loops() {
  const idx = new Map(), low = new Map(), on = new Set(), st = [], found = [];
  for (const {id: root} of shown) { if (idx.has(root)) continue;
    const work = [[root, 0]];
    while (work.length) { const top = work[work.length - 1], [v] = top;
      if (!top[1]) { idx.set(v, idx.size); low.set(v, idx.get(v)); st.push(v); on.add(v); }
      const w = out[v][top[1]++];
      if (w !== undefined) { if (!idx.has(w)) work.push([w, 0]); else if (on.has(w)) low.set(v, Math.min(low.get(v), idx.get(w))); continue; }
      work.pop();
      if (work.length) { const p = work[work.length - 1][0]; low.set(p, Math.min(low.get(p), low.get(v))); }
      if (low.get(v) === idx.get(v)) { const g = []; let w; do { w = st.pop(); on.delete(w); g.push(w); } while (w !== v); if (g.length > 1) found.push(g); }
    } }
  return found.sort((a, b) => b.length - a.length);
}

function side() {
  if (!sel) {
    const here = under(open), by = (key, n) => [...here].sort((a, b) => key(b) - key(a)).filter(f => key(f)).slice(0, n), rings = loops();
    $('side').innerHTML = `<h2>Start here</h2><p class="mid">Select a file or folder to see what it connects to. The dark lines join the folders that import each other most, with a dot at the imported end.</p>
      <div class="key"><i style="background:var(--f0)"></i><i style="background:var(--f1)"></i><i style="background:var(--f2)"></i><i style="background:var(--f3)"></i><i style="background:var(--f4)"></i></div><p class="mid">Darker blocks are imported by more files. Bigger blocks have more lines.</p>`
      + list('Most imported', '', by(f => inn[f.id].length, 8).map(f => row(f, num(inn[f.id].length, 'file'))))
      + list('Longest', '', by(f => f.lines, 5).map(f => row(f, num(f.lines, 'line'))))
      + (rings.length ? list(`Import loops (${rings.length})`, '', rings.slice(0, 8).map(g => row(F[g[0]], `${g.length} files`))) : '<h3>Import loops</h3><p class="mid">None found.</p>');
    return;
  }
  const {mine, o, i} = links(), f = sel.file, n = reach([...mine]).size;
  const rows = m => [...m].sort((a, b) => b[1].length - a[1].length || F[a[0]].path.localeCompare(F[b[0]].path)).map(([id, l]) => row(F[id], f ? '' : num(l.length, 'link')));
  const ext = [...new Set([...mine].flatMap(m => F[m].ext))].sort();
  const unseen = [...o.keys(), ...i.keys()].filter(id => !box.has(id)).length;
  $('side').innerHTML = `<h2>${esc(f ? f.name : sel.dir)}</h2><p class="mid">${f ? esc(f.dir) + '<br>' : num(mine.size, 'file') + ', '}${num([...mine].reduce((s, m) => s + F[m].lines, 0), 'line')}</p>
    <p style="margin-top:10px">${n ? `A change here could affect <strong>${num(n, 'other file')}</strong>.` : 'No other file on the map depends on this.'}</p>
    <div class="act">${f || sel.dir === open ? '' : '<button data-open>Open folder</button>'}${n ? `<button data-impact aria-pressed="${impact}">Show affected</button>` : ''}<button data-clear>Clear</button></div>`
    + (unseen && open ? `<p class="mid" style="margin-top:10px">${num(unseen, 'linked file')} outside the open folder, listed below but not drawn.</p>` : '')
    + list(`Imports ${num(o.size, 'file')}`, 'o-h', rows(o)) + list(`Imported by ${num(i.size, 'file')}`, 'i-h', rows(i))
    + (ext.length ? `<h3>Outside packages</h3><p class="mid" style="overflow-wrap:anywhere">${ext.map(esc).join(', ')}</p>` : '');
  $('side').scrollTop = 0;
}

const pick = s => { sel = s; impact = false; mark(); };
const go = d => { open = d; sel = null; impact = false; draw(); };
function show(id) { const f = F[id]; if (open && !f.path.startsWith(open + '/')) { open = ''; sel = {file: f}; impact = false; draw(); } else pick({file: f}); }

$('map').addEventListener('click', e => { const g = e.target.closest('g[data-f],g[data-d]'); if (!g) return pick(null);
  if (g.dataset.f) pick(sel?.file?.id === +g.dataset.f ? null : {file: F[g.dataset.f]});
  else pick(sel && sel.dir === g.dataset.d ? null : {dir: g.dataset.d}); });
$('map').addEventListener('dblclick', e => { const g = e.target.closest('g[data-d]'); if (g) go(g.dataset.d); });
$('path').addEventListener('click', e => { const b = e.target.closest('button'); if (b) go(b.dataset.o); });
$('side').addEventListener('click', e => { const b = e.target.closest('button'); if (!b) return;
  if (b.dataset.g) show(+b.dataset.g); else if ('open' in b.dataset) go(sel.dir); else if ('impact' in b.dataset) { impact = !impact; mark(); $('side').querySelector('[data-impact]').focus(); } else pick(null); });
for (const id of ['tests', 'docs']) $(id).addEventListener('change', () => { filter(); draw(); });

const find = () => { const q = $('q').value.trim().toLowerCase();
  $('hits').innerHTML = !q ? '' : shown.filter(f => f.path.toLowerCase().includes(q)).sort((a, b) => b.name.toLowerCase().includes(q) - a.name.toLowerCase().includes(q) || a.path.length - b.path.length).slice(0, 12)
    .map(f => `<button class="row" data-g="${f.id}"><span><b>${esc(f.name)}</b><small>${esc(f.dir)}</small></span></button>`).join('') || '<p class="mid" style="padding:10px 12px">No match among the files on show.</p>'; };
$('q').addEventListener('input', find); $('q').addEventListener('focus', find);
$('q').addEventListener('keydown', e => { if (e.key === 'Enter') $('hits').querySelector('button')?.click(); });
$('hits').addEventListener('click', e => { const b = e.target.closest('button'); if (b) { show(+b.dataset.g); $('hits').innerHTML = ''; $('q').value = ''; } });
document.addEventListener('click', e => { if (!e.target.closest('.find')) $('hits').innerHTML = ''; });
document.addEventListener('keydown', e => { if (e.key === '/' && document.activeElement !== $('q')) { e.preventDefault(); $('q').focus(); } else if (e.key === 'Escape') { $('hits').innerHTML = ''; pick(null); } });

$('name').textContent = D.name;
if (!F.some(f => f.kind === 0)) $('docs').checked = $('tests').checked = true;
filter();
const ro = new ResizeObserver(draw); ro.observe($('map'));
}
</script>
</body>
</html>
'''

if __name__ == '__main__':
    main()
