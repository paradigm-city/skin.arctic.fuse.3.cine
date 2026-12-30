#!/usr/bin/env python3
"""File checks for the skin. Needs Python 3.9+ and git, nothing else. Kodi is not started.

Usage:
  python .github/scripts/check_skin.py                      check this folder (files tracked by git)
  python .github/scripts/check_skin.py --root <folder>      check another checkout, e.g. the live skin folder
  python .github/scripts/check_skin.py --ref <tag|branch>   check a commit without switching to it
  python .github/scripts/check_skin.py --update-geometry    record cine's current sizes as the ones to protect

Checks:
  xml, json, po   files that do not parse, string ids defined twice
  addon           addon.xml fields and assets, GUI version, add-ons used but not required
  id              upstream's skin id left in after a merge
  ref             undefined variables, expressions, includes, constants, fonts, colours and strings
                  (files in 1080i/v22/ and v23/ are only loaded by those Kodi versions, so they do not count for Kodi 21)
  dup             two definitions with the same name in one file
  kodi            features the regular files must not use because Kodi 21 does not have them
  texture         images that are in neither media/, Textures.xbt nor the skin folder
  font            missing font files, and characters the Condensed font lacks but the default font has
  geometry        cine sizes and positions that were changed or lost (compared with cine-geometry.json)
  install         required add-ons missing or too old in the local Kodi (warning only)

Problems listed in known-issues.txt are shown as known and do not fail the run.
Exit code: 0 = no new problems, 1 = new problems, 2 = the checks could not run.
"""
import argparse
import io
import json
import os
import re
import struct
import subprocess
import sys
import tarfile
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
KNOWN_ISSUES = HERE / 'known-issues.txt'
GEOMETRY = HERE / 'cine-geometry.json'

SKIN_ID = 'skin.arctic.fuse.3.cine'
GUI_VERSION = '5.17.0'  # Kodi 21 Omega. Newer versions make Kodi 21 refuse the skin.
UPSTREAM = 'upstream/omega'
NEWER_KODI = re.compile(r'1080i/v\d+/')

# Includes in files that script.skinvariables generates on the user's machine (git-ignored).
GENERATED_INCLUDES = ('skinvariables-', 'script-skinvariables', 'skinshortcuts')
# Written by Kodi itself, so its content says nothing about the skin's own sizes.
GENERATED_FILES = ('1080i/script-skinviewtypes-includes.xml',)

POSITION_TAGS = {'left', 'right', 'top', 'bottom', 'width', 'height', 'centerleft', 'centerright',
                 'centertop', 'centerbottom'}
GEOMETRY_TAGS = POSITION_TAGS | {'itemgap', 'size', 'textoffsetx', 'textoffsety', 'textwidth',
                                 'spinposx', 'spinposy', 'spinwidth', 'spinheight'}
GEOMETRY_PARAM = re.compile(r'left|right|top|bottom|width|height|size|gap|pad|offset|border|_[whlrtb]$')
SIZE_VALUE = re.compile(r'-?[\d.]+[r%]?|-?[a-z]\w*')


class Tree:
    """The skin's files, read from a folder or from a git commit."""

    def __init__(self, root, ref=None):
        self.root, self.ref = Path(root), ref
        if ref:
            self.names = set(self.git('ls-tree', '-r', '-z', '--name-only', ref).decode('utf-8').split('\0')) - {''}
            wanted = [p for p in ('1080i', 'shortcuts', 'colors', 'language', 'fonts', 'addon.xml',
                                  'media/Textures.xbt') if any(n == p or n.startswith(p + '/') for n in self.names)]
            tar = tarfile.open(fileobj=io.BytesIO(self.git('archive', ref, *wanted)))
            self.data = {m.name: tar.extractfile(m).read() for m in tar if m.isfile()}
        else:
            listed = set(self.git('ls-files', '-z').decode('utf-8').split('\0')) - {''}
            self.names = {n for n in listed if (self.root / n).is_file()}
            self.data = {}
        if 'addon.xml' not in self.names:
            raise RuntimeError(f'{ref or root} does not contain a skin (no addon.xml)')

    def git(self, *args):
        done = subprocess.run(['git', *args], cwd=self.root, capture_output=True)
        if done.returncode:
            raise RuntimeError(f'git {args[0]} failed: {done.stderr.decode("utf-8", "replace").strip()}')
        return done.stdout

    def read(self, name):
        if name not in self.data:
            self.data[name] = (self.root / name).read_bytes()
        return self.data[name]

    def text(self, name):
        return self.read(name).decode('utf-8', 'replace')

    def find(self, folder, *suffixes):
        return sorted(n for n in self.names if n.startswith(folder) and n.endswith(suffixes))


class Checker:
    def __init__(self, tree):
        self.tree = tree
        self.findings = {}  # key -> (level, file, line, message)
        self.xml = {}
        self.strings = defaultdict(dict)  # language -> string id -> text

    def add(self, key, file, message, line=None, level='error'):
        self.findings.setdefault(key, (level, file, line, message))

    def run(self, addons=None, geometry=None):
        self.check_xml()
        self.check_json()
        self.check_po()
        self.skin = {f: r for f, r in self.xml.items() if f.startswith('1080i/')}
        self.check_addon()
        self.check_skin_id()
        self.check_references()
        self.check_textures()
        self.check_fonts()
        if geometry is not None:
            self.check_geometry(geometry)
        if addons:
            self.check_installed(addons)
        return self.findings

    # --- files that must parse -------------------------------------------------------------

    def check_xml(self):
        for f in self.tree.find('', '.xml'):
            if f.startswith(('.github/', 'extras/')):
                continue
            try:
                self.xml[f] = ET.fromstring(self.tree.read(f))
            except ET.ParseError as e:
                self.add(f'xml:{f}', f, f'XML does not parse: {e}', e.position[0])

    def check_json(self):
        for f in self.tree.find('shortcuts/', '.json'):
            try:
                json.loads(self.tree.read(f).decode('utf-8-sig'))
            except ValueError as e:
                self.add(f'json:{f}', f, f'JSON does not parse: {e}', getattr(e, 'lineno', None))

    def check_po(self):
        quoted = re.compile(r'(?:(msgctxt|msgid|msgid_plural|msgstr(?:\[\d\])?)\s+)?"((?:[^"\\]|\\.)*)"\s*')
        for f in self.tree.find('language/', '.po'):
            language = f.split('/')[1].replace('resource.language.', '')
            seen, field, previous, current = {}, None, None, None
            for number, line in enumerate(self.tree.text(f).lstrip('\ufeff').splitlines(), 1):
                if not line.strip() or line.startswith('#'):
                    continue
                m = quoted.fullmatch(line)
                if not m or not (m[1] or field):
                    self.add(f'po:{f}', f, f'PO file does not parse: {line.strip()[:60]}', number)
                    continue
                if not m[1]:
                    if current and field != 'msgctxt':
                        self.strings[language][current] += m[2]
                    continue
                previous, field = field, m[1]
                if field == 'msgctxt':
                    current = m[2].lstrip('#')
                    if previous == 'msgctxt':
                        self.add(f'po:{f}', f, f'msgctxt line without a text before the next one: {m[2]}', number)
                    elif current in seen:
                        self.add(f'dup:string:{language}:{current}', f,
                                 f'String {current} is defined twice (first in line {seen[current]})', number)
                    seen.setdefault(current, number)
                    self.strings[language].setdefault(current, '')
                elif current:
                    self.strings[language][current] += m[2]

    # --- addon.xml -------------------------------------------------------------------------

    def imports(self):
        root = self.xml.get('addon.xml')
        return {} if root is None else {i.get('addon'): i.get('version', '0') for i in root.iter('import')}

    def check_addon(self):
        f, root = 'addon.xml', self.xml.get('addon.xml')
        if root is None:
            return  # already reported as an XML error
        for attr in ('id', 'name', 'version', 'provider-name'):
            if not root.get(attr):
                self.add(f'addon:missing-{attr}', f, f'addon.xml has no {attr}')
        if root.get('id') not in (SKIN_ID, None):
            self.add('addon:id', f, f'The skin id is {root.get("id")}, expected {SKIN_ID}')
        if not re.fullmatch(r'\d+\.\d+\.\d+([~+.-][0-9A-Za-z.]+)?', root.get('version') or ''):
            self.add('addon:version', f, f'Version "{root.get("version")}" is not in x.y.z form')
        gui = self.imports().get('xbmc.gui')
        if gui != GUI_VERSION:
            self.add('addon:gui', f, f'xbmc.gui is {gui}, expected {GUI_VERSION} (Kodi 21 rejects newer ones)')
        for assets in root.iter('assets'):
            for el in assets:
                if el.text and el.text.strip() not in self.tree.names:
                    self.add(f'addon:asset-{el.text.strip()}', f, f'Asset {el.text.strip()} does not exist')
        required = self.imports()
        for name in self.tree.find('1080i/', '.xml') + self.tree.find('shortcuts/', '.json', '.xml'):
            for used in set(re.findall(r'resource://(resource\.[\w.]+)/', self.tree.text(name))):
                if used not in required:
                    self.add(f'addon:not-required:{used}', name, f'{used} is used but addon.xml does not require it')

    def check_installed(self, addons):
        for addon, version in self.imports().items():
            if addon.startswith('xbmc.'):
                continue  # built into Kodi
            path = Path(addons) / addon / 'addon.xml'
            have = ET.parse(path).getroot().get('version', '0') if path.is_file() else None
            number = lambda v: [int(n) for n in re.findall(r'\d+', re.split(r'[~+-]', v)[0])]
            if have is None:
                self.add(f'install:{addon}', None, f'{addon} {version} is not installed in Kodi', level='warning')
            elif number(have) < number(version):
                self.add(f'install:{addon}', None, f'{addon} is {have} in Kodi, needs {version}', level='warning')

    # --- names -----------------------------------------------------------------------------

    def check_skin_id(self):
        wrong = re.compile(r'(?<![\w/])skin\.arctic\.fuse\.3(?![\w.])')
        for f in ['addon.xml'] + self.tree.find('1080i/', '.xml') + self.tree.find('shortcuts/', '.json', '.xml', '.xmltemplate'):
            for number, line in enumerate(self.tree.text(f).splitlines(), 1):
                if wrong.search(line):
                    self.add(f'id:{f}', f, f"Upstream's skin id instead of {SKIN_ID}", number)

    def check_references(self):
        kinds = {'variable': 'variable', 'expression': 'expression', 'include': 'include', 'constant': 'constant'}
        defined, newer = defaultdict(set), defaultdict(set)
        for f, root in self.skin.items():
            local = Counter()
            for el in root.iter():
                if el.tag in kinds and el.get('name'):
                    (newer if NEWER_KODI.match(f) else defined)[kinds[el.tag]].add(el.get('name'))
                    if not el.get('condition') and '$' not in el.get('name'):
                        local[el.tag, el.get('name')] += 1
                elif el.tag == 'font' and el.find('name') is not None:
                    defined['font'].add((el.findtext('name') or '').strip())
            for (tag, name), count in local.items():
                if count > 1:
                    self.add(f'dup:{tag}:{f}:{name}', f, f'{tag} "{name}" is defined {count} times in this file')
        for f, root in self.xml.items():
            if f.startswith('colors/'):
                defined['colour'] |= {el.get('name') for el in root.iter('color')}
        defined['string'] = set(self.strings.get('en_gb', {}))
        # script.skinvariables writes these on the user's machine, from the files in shortcuts/
        for f in self.tree.find('shortcuts/', '.xmltemplate'):
            for kind, name in re.findall(r'<(variable|expression|include|constant) name="([^"${}]+)"', self.tree.text(f)):
                defined[kind].add(name)
        try:
            views = json.loads(self.tree.read('shortcuts/skinviewtypes.json'))
        except (ValueError, OSError):
            views = {}  # a broken file is already reported
        for view in views.get('viewtypes', {}):
            defined['expression'] |= {f'{views["prefix"]}_{view}', f'{views["prefix"]}_{view}_Include'}

        def ref(kind, name, f):
            name = (name or '').strip()
            if not name or '$' in name or '{' in name:
                return  # put together at runtime
            if kind == 'include' and name.startswith(GENERATED_INCLUDES):
                return
            if name not in defined[kind] and not (NEWER_KODI.match(f) and name in newer[kind]):
                self.add(f'ref:{kind}:{name}', f, f'Undefined {kind} "{name}"'
                         + (' (only defined for a newer Kodi)' if name in newer[kind] else ''))

        for f, root in self.skin.items():
            if any('$MAP[' in (el.text or '') for el in root.iter()) and not NEWER_KODI.match(f):
                self.add(f'kodi:map:{f}', f, '$MAP[...] needs Kodi 22')
            for el in root.iter():
                text = (el.text or '').strip()
                for value in [text, *el.attrib.values()]:
                    if '$' in value:
                        for kind, name in re.findall(r'\$(?:ESC)?(VAR|EXP)\[([^\],\[]+)', value):
                            ref('variable' if kind == 'VAR' else 'expression', name, f)
                    for name in re.findall(r'\$LOCALIZE\[(31\d{3})\]', value):
                        ref('string', name, f)
                    for name in re.findall(r'\[COLOR=([a-z]\w*)\]', value):
                        ref('colour', name, f)
                if el.tag == 'include' and el.get('file'):
                    name = el.get('file')
                    if f'1080i/{name}' not in self.tree.names and not name.startswith(GENERATED_INCLUDES):
                        self.add(f'ref:file:{name}', f, f'Included file {name} does not exist')
                elif el.tag == 'include' and el.get('name') is None:
                    ref('include', el.get('content') or text, f)
                elif el.tag in POSITION_TAGS and re.fullmatch(r'-?[A-Za-z_]\w*', text) and text != 'auto':
                    ref('constant', text, f)
                elif el.tag == 'font' and text:
                    ref('font', text, f)
                elif el.tag.endswith('color') and re.fullmatch(r'[a-z]\w*_\w+', text):
                    ref('colour', text, f)
                elif el.tag.startswith('label') and re.fullmatch(r'31\d{3}', text):
                    ref('string', text, f)
                diffuse = el.get('colordiffuse') or ''
                if re.fullmatch(r'[a-z]\w*_\w+', diffuse):
                    ref('colour', diffuse, f)
        for f in self.tree.find('shortcuts/', '.json', '.xml', '.xmltemplate'):
            text = self.tree.text(f)
            for name in set(re.findall(r'\$LOCALIZE\[(31\d{3})\]', text)):
                ref('string', name, f)

    # --- textures and fonts ----------------------------------------------------------------

    def packed_textures(self):
        """Names in Textures.xbt: a 9 byte header, then per file 256 bytes of name, loop, frame count, frames."""
        name = 'media/Textures.xbt'
        if name not in self.tree.names:
            return set()
        data = self.tree.read(name)
        if data[:4] != b'XBTF':
            self.add('texture:xbt', name, 'Textures.xbt is not a texture package')
            return set()
        count, position, found = struct.unpack_from('<I', data, 5)[0], 9, set()
        for _ in range(count):
            found.add(data[position:position + 256].split(b'\0')[0].decode('latin1').replace('\\', '/').lower())
            position += 264 + struct.unpack_from('<I', data, position + 260)[0] * 40
        return found

    def check_textures(self):
        files = {n.lower() for n in self.tree.names}
        media = {n[6:] for n in files if n.startswith('media/')} | self.packed_textures()
        # "ratings/ends.png" as a parameter gets the rest of its path elsewhere, so the end of a path is enough
        media |= {n[i + 1:] for n in files | media for i, c in enumerate(n) if c == '/'}
        image = re.compile(r'(?:special://skin/)?[A-Za-z0-9_./-]+\.(?:png|jpg|gif)', re.I)
        # Left out: comments, and the text $VAR[name,before,after] puts around a path at runtime
        ignore = re.compile(r'<!--.*?-->|\$(?:ESC)?(?:VAR|INFO)\[[^\]]*\]', re.S)
        sources = self.tree.find('1080i/', '.xml') + self.tree.find('shortcuts/', '.json', '.xml', '.xmltemplate')
        for f in sources:
            for path in set(image.findall(ignore.sub('$', self.tree.text(f)))):
                p = path.lower()
                if p.startswith('special://skin/'):
                    missing = p[len('special://skin/'):] not in files
                else:  # a bare name can be the end of a path that is put together at runtime
                    missing = '/' in p and p[0] not in '/.' and p not in media and f.startswith('1080i/')
                if missing:
                    self.add(f'texture:{path}', f, f'Image {path} does not exist')

    def characters(self, name):
        """Characters a font file has, from the cmap table (formats 4 and 12)."""
        data, found = self.tree.read(name), set()
        tables = {data[12 + 16 * i:16 + 16 * i]: struct.unpack_from('>I', data, 20 + 16 * i)[0]
                  for i in range(struct.unpack_from('>H', data, 4)[0])}
        cmap = tables[b'cmap']
        for i in range(struct.unpack_from('>H', data, cmap + 2)[0]):
            t = cmap + struct.unpack_from('>I', data, cmap + 8 + 8 * i)[0]
            kind = struct.unpack_from('>H', data, t)[0]
            if kind == 12:
                for g in range(struct.unpack_from('>I', data, t + 12)[0]):
                    start, end, _ = struct.unpack_from('>3I', data, t + 16 + 12 * g)
                    found.update(range(start, end + 1))
            elif kind == 4:
                n = struct.unpack_from('>H', data, t + 6)[0] // 2
                ends = struct.unpack_from(f'>{n}H', data, t + 14)
                starts = struct.unpack_from(f'>{n}H', data, t + 16 + 2 * n)
                deltas = struct.unpack_from(f'>{n}H', data, t + 16 + 4 * n)
                offsets = struct.unpack_from(f'>{n}H', data, t + 16 + 6 * n)
                for k in range(n):
                    for c in range(starts[k], ends[k] + 1):
                        glyph = c
                        if offsets[k]:
                            glyph = struct.unpack_from('>H', data, t + 16 + 6 * n + 2 * k + offsets[k] + 2 * (c - starts[k]))[0]
                        if c != 0xFFFF and (glyph if offsets[k] else (c + deltas[k]) & 0xFFFF):
                            found.add(c)
        return {chr(c) for c in found}

    def check_fonts(self):
        default = {}  # parameter -> font file, from the Font_Default include
        for root in self.skin.values():
            for include in root.iter('include'):
                if include.get('name') == 'Font_Default':
                    default.update({p.get('name'): (p.get('default') or p.text or '').strip()
                                    for p in include.findall('param')})
            for el in root.iter('filename'):
                default.setdefault(el.text.strip(), el.text.strip())
        root = self.skin.get('1080i/Font.xml')
        sets = {} if root is None else {
            s.get('id'): {p.get('name'): (p.text or '').strip() for p in s.iter('param')} for s in root.iter('fontset')}
        local = lambda v: v.lower().endswith('.ttf') and '$' not in v and '://' not in v
        for used in {v for fonts in (default, *sets.values()) for v in fonts.values() if local(v)}:
            if f'fonts/{used}' not in self.tree.names:
                self.add(f'font:file:{used}', '1080i/Font.xml', f'Font file fonts/{used} does not exist')
        if not any(local(v) for v in default.values()):
            self.add('font:default', '1080i/Font.xml', 'Font_Default not found, the fonts could not be compared')

        used_by = {}
        for f, root in self.skin.items():
            for el in root.iter():
                for value in (el.text or '', *el.attrib.values()):
                    if not value.isascii():
                        for c in value:
                            used_by.setdefault(c, f)
        for f in self.tree.find('shortcuts/', '.json'):
            for c in self.tree.text(f):
                used_by.setdefault(c, f)
        for language, texts in self.strings.items():
            for c in set(''.join(texts.values())):
                used_by.setdefault(c, f'language/resource.language.{language}/strings.po')
        used_by = {c: f for c, f in used_by.items() if ord(c) > 127 and not 0xE000 <= ord(c) <= 0xF8FF}
        for name, value in sets.get('Condensed', {}).items():
            pair = [f'fonts/{v}' for v in (value, default.get(name, ''))]
            if '_lines' in name or not all(local(p) and p in self.tree.names for p in pair):
                continue  # the "lines" fonts only draw the lines next to a caption
            for c in sorted((set(used_by) & self.characters(pair[1])) - self.characters(pair[0])):
                self.add(f'font:{value}:U+{ord(c):04X}', used_by[c],
                         f'"{c}" (U+{ord(c):04X}) is missing in {value} but {default[name]} has it')

    # --- cine's sizes and positions --------------------------------------------------------

    def geometry(self):
        """Sizes and positions as {file: {scope: Counter}}. A scope is an include or a control with an id."""
        result = {}

        def walk(el, scope, found):
            if el.tag in ('include', 'variable') and el.get('name'):
                scope = el.get('name')
            elif el.tag == 'control' and el.get('id'):
                scope = f'{scope} #{el.get("id")}'.strip()
            value = (el.text or '').strip()
            attributes = ''.join(f' {k}="{v}"' for k, v in sorted(el.attrib.items()))
            if el.tag == 'constant' and value or SIZE_VALUE.fullmatch(value) and (
                    el.tag in GEOMETRY_TAGS or el.tag == 'param' and GEOMETRY_PARAM.search(el.get('name', ''))):
                found[scope][f'<{el.tag}{attributes}>{value}'] += 1
            for child in el:
                walk(child, scope, found)

        for f, root in self.skin.items():
            if f not in GENERATED_FILES:
                result[f] = defaultdict(Counter)
                walk(root, '', result[f])
        return result

    def check_geometry(self, recorded):
        now = self.geometry()
        for f, scopes in recorded.items():
            if f in self.tree.names and f not in now:
                continue  # already reported as an XML error
            for scope, values in scopes.items():
                where = f'{f}:{scope}'
                if scope not in now.get(f, {}):
                    self.add(f'geometry:{where}', f, f'"{scope}" is gone, it had {sum(values.values())} cine sizes')
                    continue
                for value, count in values.items():
                    if now[f][scope][value] < count:
                        name = value.rsplit('>', 1)[0] + '>'
                        others = [v[len(name):] for v in now[f][scope] if v.startswith(name)]
                        self.add(f'geometry:{where}:{value}', f,
                                 f'"{scope}": cine\'s {value} is there {now[f][scope][value]} times instead of {count}'
                                 + (f' (values now: {", ".join(others[:4])})' if others else ''))


def cine_geometry(tree, base):
    """Sizes this tree has and the upstream commit it is based on does not have."""
    ours, theirs = Checker(tree), Checker(Tree(tree.root, base))
    for c in (ours, theirs):
        c.check_xml()
        c.skin = {f: r for f, r in c.xml.items() if f.startswith('1080i/')}
    if any(k.startswith('xml:') for k in ours.findings):
        raise RuntimeError('Some XML files do not parse, fix them first')
    theirs, result = theirs.geometry(), {}
    for f, scopes in sorted(ours.geometry().items()):
        for scope, values in sorted(scopes.items()):
            added = values - theirs.get(f, {}).get(scope, Counter())
            if added:
                result.setdefault(f, {})[scope] = dict(sorted(added.items()))
    return result


def update_geometry(tree, base):
    base = base or tree.git('merge-base', tree.ref or 'HEAD', UPSTREAM).decode().strip()
    flat = lambda g: {(f, s, v): n for f, scopes in g.items() for s, values in scopes.items() for v, n in values.items()}
    old = load_geometry() or {}
    new = cine_geometry(tree, base)
    before, after = flat(old), flat(new)
    for sign, a, b in (('-', before, after), ('+', after, before)):
        for key in a:
            if a[key] > b.get(key, 0) and old:
                print(sign, *key)
    GEOMETRY.write_text(json.dumps({'upstream': base, 'sizes': new}, indent=1, ensure_ascii=False) + '\n', encoding='utf-8', newline='\n')
    print(f'{sum(after.values())} cine sizes recorded in {GEOMETRY.name}, compared with upstream {base[:8]}. '
          f'Look through the - lines: those sizes are no longer protected.')


def load_geometry():
    """{file: {scope: {size: count}}}, written by --update-geometry."""
    return json.loads(GEOMETRY.read_text(encoding='utf-8'))['sizes'] if GEOMETRY.exists() else None


def load_known():
    """Known issues: one key per line, comment lines start with #."""
    if not KNOWN_ISSUES.exists():
        return set()
    lines = (l.strip() for l in KNOWN_ISSUES.read_text(encoding='utf-8').splitlines())
    return {l for l in lines if l and not l.startswith('#')}


def local_addons():
    folder = Path(os.environ.get('APPDATA', '')) / 'Kodi' / 'addons'
    return folder if os.environ.get('APPDATA') and folder.is_dir() else None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--root', default=HERE.parents[1], help='skin folder to check')
    parser.add_argument('--ref', help='check this tag, branch or commit instead of the files on disk')
    parser.add_argument('--addons', default=local_addons(), help="Kodi's addons folder (found automatically on Windows)")
    parser.add_argument('--known', action='store_true', help='also list the known issues')
    parser.add_argument('--update-geometry', nargs='?', const='', metavar='UPSTREAM_COMMIT',
                        help='record the current cine sizes')
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    try:
        tree = Tree(args.root, args.ref)
        if args.update_geometry is not None:
            update_geometry(tree, args.update_geometry)
            return 0
        findings = Checker(tree).run(args.addons, load_geometry())
    except (RuntimeError, OSError) as e:
        print(f'The checks could not run: {e}')
        return 2

    known = load_known()
    groups = defaultdict(list)
    for key, (level, file, line, message) in sorted(findings.items()):
        groups['known' if key in known else level].append(
            f'  {file + (f":{line}" if line else "") + "  " if file else ""}{message}\n      [{key}]')
    for name, title in (('known', 'Known issues'), ('warning', 'Warnings'), ('error', 'NEW PROBLEMS')):
        if groups[name] and (name != 'known' or args.known):
            print(f'{title} ({len(groups[name])})', *groups[name], '', sep='\n')
    gone = sorted(known - set(findings))
    if gone and args.known:
        print('In known-issues.txt but not found here:', *(f'  {k}' for k in gone), '', sep='\n')
    if load_geometry() is None:
        print('No cine-geometry.json, so cine sizes were not checked. Create it with --update-geometry.\n')
    print(f'{args.ref or args.root}: {len(groups["error"])} new, {len(groups["warning"])} warnings, '
          f'{len(groups["known"])} known. {"FAILED" if groups["error"] else "OK"}')
    return 1 if groups['error'] else 0


if __name__ == '__main__':
    sys.exit(main())
