#!/usr/bin/env python3
"""Self-test for check_skin.py: puts one defect at a time into the skin (in memory) and expects it to be found.

Usage: python .github/scripts/test_check_skin.py
"""
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_skin as cs

ROOT = Path(__file__).resolve().parents[2]
BASE = cs.Tree(ROOT)
CLEAN = set(cs.Checker(BASE).run(geometry=cs.load_geometry()))


class Defects(unittest.TestCase):
    def found(self, change=None, remove=()):
        """Keys of the problems that are new after changing or removing files."""
        tree = cs.Tree.__new__(cs.Tree)
        tree.root, tree.ref, tree.names, tree.data = BASE.root, None, BASE.names - set(remove), dict(BASE.data)
        for name, edit in (change or {}).items():
            before = BASE.read(name) if name in BASE.names else None
            tree.data[name] = edit(before) if callable(edit) else edit
            self.assertNotEqual(tree.data[name], before, f'the test did not change {name}')
            tree.names = tree.names | {name}
        return set(cs.Checker(tree).run(geometry=cs.load_geometry())) - CLEAN

    def insert(self, xml, name='1080i/Home.xml'):
        return self.found({name: lambda b: re.sub(rb'</(window|includes)>\s*$', xml.encode() + rb'</\1>', b)})

    def test_no_new_problems_now(self):
        self.assertEqual(CLEAN - cs.load_known(), set())

    def test_broken_xml(self):
        self.assertIn('xml:1080i/Home.xml', self.found({'1080i/Home.xml': lambda b: b.replace(b'</window>', b'')}))

    def test_merge_marker_in_json(self):
        f = 'shortcuts/skinvariables-generator.json'
        self.assertIn(f'json:{f}', self.found({f: lambda b: b'<<<<<<< HEAD\n' + b}))

    def test_broken_and_double_strings(self):
        f = 'language/resource.language.en_gb/strings.po'
        self.assertIn(f'po:{f}', self.found({f: lambda b: b + b'\nmsgctxt "#31998"\nmsgid "no end\nmsgstr ""\n'}))
        self.assertIn('dup:string:en_gb:31000', self.found({f: lambda b: b + b'\nmsgctxt "#31000"\nmsgid "a"\nmsgstr ""\n'}))

    def test_addon_xml(self):
        gui = f'"xbmc.gui" version="{cs.GUI_VERSION}"'.encode()
        self.assertEqual(self.found({'addon.xml': lambda b: b.replace(gui, b'"xbmc.gui" version="5.18.0"')}), {'addon:gui'})
        self.assertIn('addon:asset-fanart.jpg', self.found(remove=['fanart.jpg']))
        self.assertIn('addon:not-required:resource.font.test', self.insert('<a>resource://resource.font.test/a.ttf</a>'))

    def test_upstream_skin_id(self):
        self.assertEqual(self.insert('<a>RunScript(skin.arctic.fuse.3)</a>'), {'id:1080i/Home.xml'})
        self.assertEqual(self.insert('<a>RunScript(skin.arctic.fuse.3.cine)</a>'), set())

    def test_undefined_names(self):
        for xml, key in (('<label>$VAR[Nope]</label>', 'variable:Nope'), ('<visible>$EXP[Nope]</visible>', 'expression:Nope'),
                         ('<include>Nope</include>', 'include:Nope'), ('<include content="Nope" />', 'include:Nope'),
                         ('<width>nope_w</width>', 'constant:nope_w'), ('<font>font_nope</font>', 'font:font_nope'),
                         ('<textcolor>nope_100</textcolor>', 'colour:nope_100'), ('<include file="nope.xml" />', 'file:nope.xml')):
            with self.subTest(xml):
                self.assertEqual(self.insert(xml), {f'ref:{key}'})

    def test_undefined_string(self):
        f = 'language/resource.language.en_gb/strings.po'
        for label in (b'31001', b'$LOCALIZE[31001]'):
            with self.subTest(label):
                self.assertIn('ref:string:31001', self.found({
                    f: lambda b: b.replace(b'"#31001"', b'"#30001"'),
                    '1080i/Home.xml': lambda b: b.replace(b'</window>', b'<label>' + label + b'</label></window>')}))

    def test_newer_kodi(self):
        self.assertEqual(self.insert('<label>$MAP[Any,ListItem.MPAA]</label>'), {'kodi:map:1080i/Home.xml'})
        newer = {'1080i/v22/Test.xml': b'<includes><variable name="New"><value>$MAP[Any,ListItem.MPAA]</value></variable>'
                                       b'<variable name="Other"><value>$VAR[New]</value></variable></includes>'}
        self.assertEqual(self.found(newer), set())
        self.assertEqual(self.found({**newer, '1080i/Home.xml': lambda b: b.replace(b'</window>', b'<a>$VAR[New]</a></window>')}),
                         {'ref:variable:New'})

    def test_runtime_names_are_ignored(self):
        self.assertEqual(self.insert('<include>skinvariables-x</include><include>$PARAM[x]</include><width>auto</width>'
                                     '<texture>$VAR[Any,,nope/a.png]</texture>') - {'ref:variable:Any'}, set())

    def test_double_definition(self):
        xml = '<variable name="Twice"><value>a</value></variable>' * 2
        self.assertEqual(self.insert(xml, '1080i/Includes_Labels.xml'), {'dup:variable:1080i/Includes_Labels.xml:Twice'})

    def test_missing_images(self):
        self.assertEqual(self.insert('<texture>nope/a.png</texture>'), {'texture:nope/a.png'})
        self.assertEqual(self.insert('<texture>special://skin/extras/nope.png</texture>'), {'texture:special://skin/extras/nope.png'})
        used = re.findall(r'>special://skin/(extras/[\w/-]+\.png)<', ''.join(BASE.text(f) for f in BASE.find('1080i/', '.xml')))
        image = next(i for i in used if i in BASE.names)
        self.assertIn(f'texture:special://skin/{image}', self.found(remove=[image]))

    def test_texture_package(self):
        packed = cs.Checker(BASE).packed_textures()
        self.assertGreater(len(packed), 1000)
        self.assertEqual({p for p in packed if not p.endswith(('.png', '.jpg', '.gif'))}, set())
        self.assertIn('texture:xbt', self.found({'media/Textures.xbt': b'not a package'}))

    def test_fonts(self):
        self.assertIn('font:file:RobotoCondensed-Bold.ttf', self.found(remove=['fonts/RobotoCondensed-Bold.ttf']))
        # A character Inter has and Roboto Condensed does not have
        inter, roboto = (cs.Checker(BASE).characters(f'fonts/{n}-Regular.ttf') for n in ('Inter', 'RobotoCondensed'))
        self.assertTrue({'A', 'z', 'é', '€'} <= inter & roboto)
        c = min(x for x in inter - roboto if ord(x) > 0x2000 and not 0xE000 <= ord(x) <= 0xF8FF)
        self.assertIn(f'font:RobotoCondensed-Regular.ttf:U+{ord(c):04X}', self.insert(f'<label>{c}</label>'))

    def test_lost_cine_size(self):
        f = '1080i/Includes_Font.xml'
        self.assertEqual(self.found({f: lambda b: b.replace(b'"size_main">22<', b'"size_main">28<')}),
                         {f'geometry:{f}:Font_Default:<param name="size_main">22'})
        f = '1080i/Includes_OSD.xml'
        self.assertIn(f'geometry:{f}:OSD_Progress_Labels',
                      self.found({f: lambda b: b.replace(b'"OSD_Progress_Labels"', b'"Renamed"')}))

    def test_reformatting_is_not_a_lost_size(self):
        found = self.found({'1080i/Includes_OSD.xml': lambda b: b.replace(b'    ', b'\t')})
        self.assertEqual(found, set())


def main():
    if len(sys.argv) > 1:
        unittest.main()
    # Without arguments: spread the tests over a few processes
    names = [f'Defects.{n}' for n in unittest.TestLoader().getTestCaseNames(Defects)]
    count = max(2, (os.cpu_count() or 4) // 2)
    parts = [subprocess.Popen([sys.executable, __file__, *names[i::count]], stderr=subprocess.PIPE, text=True)
             for i in range(count)]
    reports = [p.communicate()[1] for p in parts]
    failed = [r for p, r in zip(parts, reports) if p.returncode]
    print(*failed, sep='\n')
    print(f'{len(names)} tests, ' + ('FAILED' if failed else 'OK'))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
