"""End-to-end test of the site app: start it on a scratch public/ dir, upload
the sample PDF through /api/upload, and check routing + publishing.

Run:  python3 test/test_app.py
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
SAMPLE = os.path.join(ROOT, 'samples', 'WG_2026_08_02.pdf')

# Filename-date corroboration (clears the OCR verify warning): every naming
# style in the backlog, plus the reconvert source path.
sys.path.insert(0, ROOT)
import app as app_mod  # noqa: E402
assert app_mod.filename_matches_date('WG 010823.pdf', '2023-01-08')
assert app_mod.filename_matches_date('WG_2025_04_13.pdf', '2025-04-13')
assert app_mod.filename_matches_date('WG 4.16.23 PDF.pdf', '2023-04-16')
assert app_mod.filename_matches_date('2023-10-01/source.pdf', '2023-10-01')
assert not app_mod.filename_matches_date('WG 010823.pdf', '2023-01-15')
assert not app_mod.filename_matches_date(None, '2023-01-08')

# Timestamps are Pacific wall-clock everywhere: new stamps carry the offset;
# legacy stamps have none recorded — they came from the droplet's UTC clock,
# so naive parses as UTC and converts too.
assert app_mod.PACIFIC is not None, 'tzdata available'
assert str(app_mod.now_pacific().utcoffset()) in ('-1 day, 17:00:00',
                                                  '-1 day, 16:00:00')
assert app_mod.fmt_at('2026-08-06T10:00:00-07:00') == '2026-08-06T10:00:00 PT'
assert app_mod.fmt_at('2026-01-06T18:00:00+00:00') == '2026-01-06T10:00:00 PT', \
    'stamps from any zone display as Pacific'
assert app_mod.fmt_at('2026-08-05T10:00:00') == '2026-08-05T03:00:00 PT', \
    'legacy naive stamps are UTC — converted, not shown raw'
assert app_mod.fmt_at('2026-01-05T02:00:00') == '2026-01-04T18:00:00 PT', \
    'winter legacy stamps convert at PST and may cross the date line'
assert app_mod.fmt_at(None) == '' and app_mod.fmt_at('junk') == 'junk'

# --- AI article scanner: digest, response parsing, and repair application run
# without a key or network (the HTTP transport is injected).
from wgconvert import aiscan  # noqa: E402

_g = {
    'dateISO': '2026-08-02', 'season': None, 'welcome': None,
    'order': [
        {'kind': 'stage', 'text': 'please stand as you are able'},
        {'kind': 'item', 'type': 'plain', 'label': None, 'title': None,
         'titleQuoted': False, 'who': None, 'note': None,
         'body': [{'type': 'para',
                   'text': 'Please remain seated during the postlude.'}]},
        {'kind': 'item', 'type': 'prayer', 'label': 'Blessing', 'title': None,
         'titleQuoted': False, 'who': None, 'note': None,
         'body': [{'type': 'prayer', 'text': 'Go in peace. Amen.'},
                  {'type': 'para',
                   'text': 'The <b>potluck</b> is next Sunday at noon.'}]},
    ],
    'announcements': [
        {'heading': None, 'kind': 'note', 'text': 'LEISURE WORLD COMMUNITY CHURCH'},
        {'heading': 'Concert', 'kind': 'note', 'text': 'Duo concert Sunday at 3:00 PM.'},
    ],
    'specialEvents': [], 'notes': [], 'warnings': [],
}
_digest = aiscan.guide_digest(_g)
assert _digest['order'][1]['i'] == 1 and _digest['announcements'][1]['i'] == 1
assert _digest['order'][2]['body'][1]['j'] == 1


def _canned(findings):
    return {'model': 'claude-opus-5', 'stop_reason': 'end_turn',
            'usage': {'input_tokens': 10, 'output_tokens': 5},
            'content': [{'type': 'text', 'text': json.dumps(
                {'summary': 'reviewed', 'findings': findings})}]}


def _fix(op, **kw):
    return {'op': op, 'orderIndex': None, 'blockIndex': None,
            'annIndex': None, 'eventIndex': None, 'heading': None, **kw}


def _fake_transport(payload, api_key):
    assert api_key == 'test-key'
    assert payload['model'] == 'claude-opus-5'
    assert payload['fallbacks'] == 'default', 'refusal fallback opted in'
    assert payload['output_config']['format']['type'] == 'json_schema'
    assert 'please stand' in payload['messages'][0]['content']
    return _canned([
        {'path': 'order[1]', 'quote': 'Please remain seated',
         'issue': 'untitled item is a page direction', 'current': 'content',
         'proposed': 'stage', 'confidence': 'high',
         'fix': _fix('item_to_stage', orderIndex=1)},
        {'path': 'order[2].body[1]', 'quote': 'The <b>potluck</b> is next Sunday',
         'issue': 'announcement inside the blessing', 'current': 'content',
         'proposed': 'announcement', 'confidence': 'high',
         'fix': _fix('para_to_announcement', orderIndex=2, blockIndex=1,
                     heading='Potluck')},
        {'path': 'announcements[0]', 'quote': 'LEISURE WORLD COMMUNITY CHURCH',
         'issue': 'masthead page furniture', 'current': 'announcement',
         'proposed': 'discard', 'confidence': 'high',
         'fix': _fix('discard_announcement', annIndex=0)},
        {'path': 'announcements[1]', 'quote': 'NOT ACTUALLY IN THE GUIDE',
         'issue': 'stale finding must be skipped', 'current': 'announcement',
         'proposed': 'discard', 'confidence': 'medium',
         'fix': _fix('discard_announcement', annIndex=1)},
        {'path': 'welcome', 'quote': 'something', 'issue': 'flag only',
         'current': 'content', 'proposed': 'announcement', 'confidence': 'low',
         'fix': _fix('none')},
    ])


_scan = aiscan.scan_guide(_g, 'test-key', transport=_fake_transport)
assert [f['id'] for f in _scan['findings']] == ['f1', 'f2', 'f3', 'f4', 'f5']
assert all(f['status'] == 'open' for f in _scan['findings'])
assert _scan['findings'][4]['fix'] is None, 'op "none" becomes flag-only'
_g2, _res = aiscan.apply_findings(_g, _scan['findings'],
                                  ['f1', 'f2', 'f3', 'f4', 'f5'])
assert _res['f1'] is None and _res['f2'] is None and _res['f3'] is None
assert 'no longer exists' in _res['f4'], 'vanished quote refused, not applied'
assert 'no mechanical fix' in _res['f5']
assert _g2['order'][1] == {'kind': 'stage',
                           'text': 'Please remain seated during the postlude.'}
assert [b['text'] for b in _g2['order'][2]['body']] == ['Go in peace. Amen.']
assert [a['heading'] for a in _g2['announcements']] == ['Concert', 'Potluck'], \
    'furniture discarded, potluck moved — text preserved verbatim'
assert _g2['announcements'][1]['text'] == 'The <b>potluck</b> is next Sunday at noon.'
assert _g['order'][1]['kind'] == 'item', 'apply works on a copy'

# verification is typography-tolerant: a quote in plain ASCII matches the
# printed curly quotes/dashes — while the moved text keeps its typography.
_g3 = {'order': [], 'welcome': {'heading': 'Welcome', 'who': None, 'body': [
           {'type': 'para', 'text': 'Coffee with Pastor is Tuesday at 10 AM.'}]},
       'announcements': [{'heading': None, 'kind': 'note',
                          'text': 'Please stand — it’s “time”.'}],
       'specialEvents': []}
_g4, _res = aiscan.apply_findings(_g3, [
    {'id': 'a1', 'quote': 'please stand - it\'s "time"', 'issue': 'x',
     'current': 'announcement', 'proposed': 'stage', 'confidence': 'high',
     'status': 'open', 'fix': _fix('announcement_to_stage', annIndex=0,
                                   orderIndex=0)},
    {'id': 'a2', 'quote': 'Coffee with Pastor', 'issue': 'x',
     'current': 'content', 'proposed': 'announcement', 'confidence': 'high',
     'status': 'open', 'fix': _fix('welcome_to_announcement', blockIndex=0,
                                   heading='Coffee with Pastor')},
], ['a1', 'a2'])
assert _res == {'a1': None, 'a2': None}, _res
assert _g4['order'] == [{'kind': 'stage', 'text': 'Please stand — it’s “time”.'}]
assert _g4['welcome']['body'] == []
assert _g4['announcements'] == [{'heading': 'Coffee with Pastor', 'kind': 'note',
                                 'text': 'Coffee with Pastor is Tuesday at 10 AM.'}]

_g5 = {'order': [], 'announcements': [], 'welcome': None,
       'specialEvents': [{'heading': 'Duo Concert', 'paragraphs': ['At 3 PM.'],
                          'note': None, 'sectionTitle': 'Coming Up'}]}
_g6, _res = aiscan.apply_findings(_g5, [
    {'id': 'e1', 'quote': 'Duo Concert', 'issue': 'x',
     'current': 'announcement', 'proposed': 'announcement',
     'confidence': 'high', 'status': 'open',
     'fix': _fix('event_to_announcement', eventIndex=0)}], ['e1'])
assert _res == {'e1': None} and _g6['specialEvents'] == []
assert _g6['announcements'] == [{'heading': 'Duo Concert', 'kind': 'note',
                                 'text': 'At 3 PM.'}]

# discard_para drops page-furniture body blocks (masthead/letterhead
# residue); an untitled item emptied by the discards is pruned, not left as
# a blank entry.
_g7 = {'order': [
        {'kind': 'item', 'type': 'plain', 'label': None, 'title': None,
         'titleQuoted': False, 'who': None, 'note': None,
         'body': [{'type': 'para',
                   'text': 'Seal Beach, CA 90740-5307 (562) 431-2503'},
                  {'type': 'para', 'text': '« COMMUNITY he CHURCH Word'}]},
        {'kind': 'item', 'type': 'plain', 'label': 'Welcome', 'title': None,
         'titleQuoted': False, 'who': None, 'note': None,
         'body': [{'type': 'para', 'text': 'Good morning and welcome.'}]},
    ], 'announcements': [], 'specialEvents': [], 'welcome': None}
_g8, _res = aiscan.apply_findings(_g7, [
    {'id': 'p1', 'quote': 'Seal Beach, CA 90740-5307', 'issue': 'letterhead',
     'current': 'content', 'proposed': 'discard', 'confidence': 'high',
     'status': 'open',
     'fix': _fix('discard_para', orderIndex=0, blockIndex=0)},
    {'id': 'p2', 'quote': '« COMMUNITY he CHURCH Word',
     'issue': 'banner residue', 'current': 'content', 'proposed': 'discard',
     'confidence': 'high', 'status': 'open',
     'fix': _fix('discard_para', orderIndex=0, blockIndex=1)},
], ['p1', 'p2'])
assert _res == {'p1': None, 'p2': None}, _res
assert len(_g8['order']) == 1 and _g8['order'][0]['label'] == 'Welcome', \
    'furniture dropped and the emptied untitled item pruned'
assert _g8['order'][0]['body'][0]['text'] == 'Good morning and welcome.'

# stale indexes are recoverable: the applier relocates the quoted text and
# applies only when it matches exactly one plausible target — equal matches
# refuse rather than guess.
_g9 = {'order': [], 'welcome': None, 'specialEvents': [],
       'announcements': [
           {'heading': 'New', 'kind': 'note', 'text': 'Inserted since the scan.'},
           {'heading': None, 'kind': 'note',
            'text': 'LEISURE WORLD COMMUNITY CHURCH'}]}
_g10, _res = aiscan.apply_findings(_g9, [
    {'id': 'r1', 'quote': 'LEISURE WORLD COMMUNITY CHURCH', 'issue': 'x',
     'current': 'announcement', 'proposed': 'discard', 'confidence': 'high',
     'status': 'open', 'fix': _fix('discard_announcement', annIndex=0)}],
    ['r1'])
assert _res['r1'] is None, _res
assert [a['heading'] for a in _g10['announcements']] == ['New'], \
    'stale index relocated by quote — the right entry removed'

_g11 = {'order': [], 'welcome': None, 'specialEvents': [],
        'announcements': [{'heading': None, 'kind': 'note', 'text': 'dup'},
                          {'heading': None, 'kind': 'note', 'text': 'dup'},
                          {'heading': None, 'kind': 'note', 'text': 'other'}]}
_g12, _res = aiscan.apply_findings(_g11, [
    {'id': 'r2', 'quote': 'dup', 'issue': 'x', 'current': 'announcement',
     'proposed': 'discard', 'confidence': 'high', 'status': 'open',
     'fix': _fix('discard_announcement', annIndex=2)}], ['r2'])
assert 'ambiguous' in _res['r2'], 'never guesses between equal matches'
assert len(_g12['announcements']) == 3, 'nothing removed on ambiguity'

# a refusal from the safety classifiers is an error, not an empty scan
try:
    aiscan.scan_guide(_g, 'test-key', transport=lambda p, k: {
        'stop_reason': 'refusal', 'content': []})
    raise AssertionError('refusal must raise')
except RuntimeError as e:
    assert 'declined' in str(e)

# --- scripture verse-number agent: a dedicated pass reads the scripture
# section against each passage reference and fixes labeling with markup-only
# moves — wrap a bare verse number in <sup>, unwrap a wrong one. Same
# injected transport, no key or network.
_vg = {
    'dateISO': '2026-08-02', 'season': None, 'welcome': None,
    'order': [
        {'kind': 'stage', 'text': 'please stand as you are able'},
        {'kind': 'item', 'type': 'scripture', 'label': 'Scripture',
         'title': None, 'titleQuoted': False, 'who': None, 'note': None,
         'body': [
            {'type': 'ref', 'text': 'Matthew 14:13-15'},
            {'type': 'verse', 'text':
             '<sup>13</sup> Now when Jesus heard this, he withdrew. '
             '14 When he went ashore, he saw a crowd of 14 people. '
             '<sup>15</sup> When it was evening, at <sup>3</sup>:00 '
             'the disciples came to him.'},
         ]},
    ],
    'announcements': [], 'specialEvents': [], 'notes': [], 'warnings': [],
}
_vd = aiscan.verse_digest(_vg)
assert [it['i'] for it in _vd['scripture']] == [1], 'scripture items only'
assert _vd['scripture'][0]['body'][0]['text'] == 'Matthew 14:13-15'
assert '<sup>13</sup>' in _vd['scripture'][0]['body'][1]['text'], \
    'raw markup reaches the agent'

# a guide with no scripture is skipped without an API call
assert aiscan.scan_verses(_g, 'test-key', transport=lambda p, k: (
    (_ for _ in ()).throw(AssertionError('must not call the API')))) is None


def _vfix(op, **kw):
    return {'op': op, 'orderIndex': None, 'blockIndex': None,
            'number': None, **kw}


def _verse_transport(payload, api_key):
    assert api_key == 'test-key'
    assert payload['model'] == 'claude-opus-5'
    assert payload['fallbacks'] == 'default'
    assert 'verse-number checker' in payload['system']
    assert payload['output_config']['format']['type'] == 'json_schema'
    assert 'Now when Jesus heard' in payload['messages'][0]['content']
    assert 'please stand' not in payload['messages'][0]['content'], \
        'the verse agent reads the scripture section only'
    return _canned([
        {'path': 'order[1].body[1]', 'quote': '14 When he went ashore',
         'issue': 'verse 14 is bare, not superscripted', 'current': 'bare',
         'proposed': 'superscript', 'confidence': 'high',
         'fix': _vfix('sup_verse', orderIndex=1, blockIndex=1, number=14)},
        {'path': 'order[1].body[1]', 'quote': 'at <sup>3</sup>:00',
         'issue': 'a clock time superscripted as if a verse',
         'current': 'superscripted', 'proposed': 'plain',
         'confidence': 'high',
         'fix': _vfix('unsup_verse', orderIndex=1, blockIndex=1, number=3)},
        {'path': 'order[1].body[1]', 'quote': '<sup>15</sup> When it was evening',
         'issue': 'verse 16 dropped by OCR — no markup-only fix',
         'current': 'missing', 'proposed': 'flag', 'confidence': 'low',
         'fix': _vfix('none')},
    ])


_vscan = aiscan.scan_verses(_vg, 'test-key', transport=_verse_transport)
assert [f['id'] for f in _vscan['findings']] == ['v1', 'v2', 'v3'], \
    'verse ids never collide with the classifier pass'
assert _vscan['findings'][2]['fix'] is None, 'missing number is flag-only'
_vg2, _res = aiscan.apply_findings(_vg, _vscan['findings'], ['v1', 'v2'])
assert _res == {'v1': None, 'v2': None}, _res
_vt = _vg2['order'][1]['body'][1]['text']
assert '<sup>14</sup> When he went ashore' in _vt, _vt
assert 'crowd of 14 people' in _vt, \
    'the prose 14 untouched — the quote context picks the verse boundary'
assert 'at 3:00 the disciples' in _vt, _vt
assert '<sup>13</sup>' in _vt and '<sup>15</sup>' in _vt, \
    'correct labels untouched'
assert _vg['order'][1]['body'][1]['text'].count('<sup>') == 3, \
    'apply works on a copy'

# a quote without disambiguating context refuses between equal matches
_vg3, _res = aiscan.apply_findings(_vg, [
    {'id': 'x1', 'quote': '14', 'issue': 'x', 'current': 'bare',
     'proposed': 'superscript', 'confidence': 'high', 'status': 'open',
     'fix': _vfix('sup_verse', orderIndex=1, blockIndex=1, number=14)}],
    ['x1'])
assert 'ambiguous' in _res['x1'], _res
assert _vg3['order'][1]['body'][1]['text'] == \
    _vg['order'][1]['body'][1]['text'], 'nothing changed on ambiguity'

# a stale block index relocates by quote, like every other fix
_vg4, _res = aiscan.apply_findings(_vg, [
    {'id': 'x2', 'quote': '14 When he went ashore', 'issue': 'x',
     'current': 'bare', 'proposed': 'superscript', 'confidence': 'high',
     'status': 'open',
     'fix': _vfix('sup_verse', orderIndex=0, blockIndex=5, number=14)}],
    ['x2'])
assert _res == {'x2': None}, _res
assert '<sup>14</sup> When he went ashore' in _vg4['order'][1]['body'][1]['text']

# OCR-garbled verse numbers — the backlog's dominant failure: the printed
# superscript digits misread as apostrophes, degree signs, or letters fused
# onto the next word. fix_verse restores the printed <sup>N</sup> and
# touches nothing else; insert_verse re-inserts a number OCR dropped
# entirely, anchored at the verse's first words.
_gg = {
    'dateISO': '2023-01-22', 'welcome': None,
    'order': [
        {'kind': 'item', 'type': 'scripture', 'label': 'Scripture',
         'title': None, 'titleQuoted': False, 'who': None, 'note': None,
         'body': [
            {'type': 'ref', 'text': 'Matthew 4:18-22'},
            {'type': 'verse', 'text':
             "'8As he walked by the Sea of Galilee, he saw two brothers. "
             '7°lmmediately they left their nets and followed him. '
             'Sand they were baptized by him in the river Jordan. '
             'at <sup>1!</sup> On the way to Jerusalem. '
             'You have multiplied the nation, you have increased its joy.'},
         ]},
    ], 'announcements': [], 'specialEvents': []}


def _vf(op, **kw):
    return {'op': op, 'orderIndex': 0, 'blockIndex': 1, 'number': None,
            'garbled': None, **kw}


_gg2, _res = aiscan.apply_findings(_gg, [
    {'id': 'g1', 'quote': "'8As he walked by the Sea", 'issue': 'x',
     'current': 'garbled', 'proposed': 'superscript', 'confidence': 'high',
     'status': 'open', 'fix': _vf('fix_verse', number=18, garbled="'8")},
    {'id': 'g2', 'quote': '7°lmmediately they left', 'issue': 'x',
     'current': 'garbled', 'proposed': 'superscript', 'confidence': 'high',
     'status': 'open', 'fix': _vf('fix_verse', number=20, garbled='7°')},
    {'id': 'g3', 'quote': 'Sand they were baptized', 'issue': 'x',
     'current': 'garbled', 'proposed': 'superscript', 'confidence': 'high',
     'status': 'open', 'fix': _vf('fix_verse', number=6, garbled='S')},
    {'id': 'g4', 'quote': 'at <sup>1!</sup> On the way', 'issue': 'x',
     'current': 'garbled', 'proposed': 'superscript', 'confidence': 'high',
     'status': 'open', 'fix': _vf('fix_verse', number=11,
                                  garbled='<sup>1!</sup>')},
    {'id': 'g5', 'quote': 'You have multiplied the nation', 'issue': 'x',
     'current': 'missing', 'proposed': 'superscript', 'confidence': 'high',
     'status': 'open', 'fix': _vf('insert_verse', number=3)},
    {'id': 'g6', 'quote': 'baptized by him in the river Jordan', 'issue': 'x',
     'current': 'garbled', 'proposed': 'superscript', 'confidence': 'high',
     'status': 'open', 'fix': _vf('fix_verse', number=9, garbled='baptized')},
], ['g1', 'g2', 'g3', 'g4', 'g5', 'g6'])
_gt = _gg2['order'][0]['body'][1]['text']
assert _res['g1'] is None and '<sup>18</sup> As he walked' in _gt, (_res, _gt)
assert _res['g2'] is None and '<sup>20</sup> lmmediately' in _gt, \
    'the number is restored; the misread word next to it is left for a human'
assert _res['g3'] is None and '<sup>6</sup> and they were baptized' in _gt, \
    'a letter fused from the misread number is peeled off the intact word'
assert _res['g4'] is None and 'at <sup>11</sup> On the way' in _gt, \
    'garbled digits inside an existing <sup> are corrected in place'
assert _res['g5'] is None \
    and '<sup>3</sup> You have multiplied the nation' in _gt
assert 'looks like a word' in _res['g6'], \
    'a real word is never consumed as a garbled number'

# repair ops survive the response-parse gate like the markup-only ones
_vscan2 = aiscan.scan_verses(_vg, 'test-key', transport=lambda p, k: _canned([
    {'path': 'x', 'quote': "'8As he walked", 'issue': 'garbled',
     'current': 'garbled', 'proposed': 'superscript', 'confidence': 'high',
     'fix': {'op': 'fix_verse', 'orderIndex': 1, 'blockIndex': 1,
             'number': 18, 'garbled': "'8"}}]))
assert _vscan2['findings'][0]['fix']['op'] == 'fix_verse'

# --- photo verifier: the crops published in the Photos section go to a
# vision agent that flags sheet music or unrelated printed text the pixel
# heuristics let through; the only mechanical fix drops the crop from the
# inventory (verified by filename), recrop advice stays flag-only.
import base64  # noqa: E402

_pg = {
    'dateISO': '2026-08-02', 'order': [], 'announcements': [],
    'specialEvents': [], 'images': [
        {'page': 5, 'top': 100, 'left': 50, 'width': 400, 'height': 300,
         'image': 'photo-5-1.jpg', 'caption': 'The choir in the courtyard.'},
        {'page': 7, 'top': 200, 'left': 50, 'width': 400, 'height': 300,
         'image': 'photo-7-2.jpg', 'caption': None},
        {'page': 9, 'top': 0, 'left': 0, 'width': 10, 'height': 10,
         'image': None, 'caption': None},          # never materialized
    ],
}
_pdir = tempfile.mkdtemp(prefix='lwcc-photos-')
open(os.path.join(_pdir, 'photo-5-1.jpg'), 'wb').write(b'\xff\xd8jpegONE')
open(os.path.join(_pdir, 'photo-7-2.jpg'), 'wb').write(b'\xff\xd8jpegTWO')
assert aiscan.photo_files(_pg, _pdir) == [
    (0, 'photo-5-1.jpg', b'\xff\xd8jpegONE'),
    (1, 'photo-7-2.jpg', b'\xff\xd8jpegTWO')], \
    'entries without a crop on disk are skipped'

# a guide with nothing materialized is skipped without an API call
assert aiscan.scan_photos({'images': []}, _pdir, 'test-key',
                          transport=lambda p, k: (_ for _ in ()).throw(
                              AssertionError('must not call the API'))) is None


def _photo_transport(payload, api_key):
    assert api_key == 'test-key'
    assert 'photo reviewer' in payload['system']
    assert payload['output_config']['format']['type'] == 'json_schema'
    content = payload['messages'][0]['content']
    texts = [b for b in content if b['type'] == 'text']
    images = [b for b in content if b['type'] == 'image']
    assert len(texts) == 2 and len(images) == 2, 'one label per crop'
    assert 'The choir in the courtyard.' in texts[0]['text']
    assert 'photo-7-2.jpg' in texts[1]['text']
    assert images[1]['source'] == {
        'type': 'base64', 'media_type': 'image/jpeg',
        'data': base64.b64encode(b'\xff\xd8jpegTWO').decode('ascii')}, \
        'the crop bytes reach the agent as an image block'
    return _canned([
        {'path': 'images[1]', 'quote': 'photo-7-2.jpg',
         'issue': 'staff lines and notes fill the crop — engraved music',
         'current': 'sheet_music', 'proposed': 'drop', 'confidence': 'high',
         'fix': {'op': 'drop_photo', 'imageIndex': 1,
                 'image': 'photo-7-2.jpg'}},
        {'path': 'images[0]', 'quote': 'photo-5-1.jpg',
         'issue': 'a slice of the announcements column rides along the edge',
         'current': 'mixed', 'proposed': 'recrop', 'confidence': 'low',
         'fix': {'op': 'none', 'imageIndex': None, 'image': None}},
    ])


_pscan = aiscan.scan_photos(_pg, _pdir, 'test-key',
                            transport=_photo_transport)
assert [f['id'] for f in _pscan['findings']] == ['p1', 'p2'], \
    'photo ids never collide with the other agents'
assert _pscan['findings'][1]['fix'] is None, 'recrop advice is flag-only'
_pg2, _res = aiscan.apply_findings(_pg, _pscan['findings'], ['p1', 'p2'])
assert _res['p1'] is None and 'no mechanical fix' in _res['p2'], _res
assert [im['image'] for im in _pg2['images']] == ['photo-5-1.jpg', None], \
    'the sheet-music crop left the inventory, the real photo stayed'
assert len(_pg['images']) == 3, 'apply works on a copy'

# a stale image index relocates by filename; an unknown filename refuses
_pg3, _res = aiscan.apply_findings(_pg, [
    {'id': 'x1', 'quote': 'photo-7-2.jpg', 'issue': 'x',
     'current': 'sheet_music', 'proposed': 'drop', 'confidence': 'high',
     'status': 'open',
     'fix': {'op': 'drop_photo', 'imageIndex': 0, 'image': 'photo-7-2.jpg'}}],
    ['x1'])
assert _res == {'x1': None}, _res
assert 'photo-7-2.jpg' not in [im['image'] for im in _pg3['images']]
_pg4, _res = aiscan.apply_findings(_pg, [
    {'id': 'x2', 'quote': 'photo-9-9.jpg', 'issue': 'x',
     'current': 'text', 'proposed': 'drop', 'confidence': 'high',
     'status': 'open',
     'fix': {'op': 'drop_photo', 'imageIndex': 5, 'image': 'photo-9-9.jpg'}}],
    ['x2'])
assert _res['x2'] and len(_pg4['images']) == 3, 'vanished crop refused'
shutil.rmtree(_pdir, ignore_errors=True)

# --- merge re-convert: the published (hand-edited) guide is the skeleton;
# a fresh conversion contributes markup/accents for canonically identical
# text, heading accents, and the page-image inventory. Edited text has no
# canonical match and passes through untouched; ambiguous matches are
# never guessed at.
from wgconvert.merge import merge_guides  # noqa: E402

_cur = {'welcome': None, 'order': [
            {'kind': 'item', 'type': 'prayer', 'label': 'Blessing', 'title': None,
             'titleQuoted': False, 'who': None, 'note': None,
             'body': [{'type': 'prayer', 'text': 'Go in peace. Amen.'}]}],
        'announcements': [
            {'heading': 'Coffee', 'kind': 'note', 'text': 'Same words here.', 'color': None},
            {'heading': 'Picnic', 'kind': 'note', 'text': 'dup', 'color': None},
            {'heading': 'Edited', 'kind': 'note', 'text': 'Rewritten by hand.',
             'color': 'blue'}],
        'specialEvents': [], 'prayerRequests': [],
        'flyers': [{'page': 9, 'image': 'flyer-9.jpg'}],
        'images': [
            {'page': 5, 'top': 100, 'left': 50, 'width': 400, 'height': 300,
             'image': 'photo-5-1.jpg', 'caption': 'Hand-written caption.'},
            {'page': 7, 'top': 200, 'left': 50, 'width': 400, 'height': 300,
             'image': 'photo-7-2.jpg', 'caption': None}],
        'notes': [], 'dateISO': '2026-01-04'}
_frs = {'welcome': None, 'order': [
            {'kind': 'item', 'type': 'prayer', 'label': 'Blessing', 'title': None,
             'titleQuoted': False, 'who': None, 'note': None,
             'body': [{'type': 'prayer', 'text': 'Go in peace.  Amen.'}]}],
        'announcements': [
            {'heading': 'Coffee', 'kind': 'note',
             'text': '<span class="fc-maroon">Same words</span> here.', 'color': 'maroon'},
            {'heading': 'Picnic', 'kind': 'note', 'text': '<b>dup</b>', 'color': 'green'},
            {'heading': 'Picnic', 'kind': 'note', 'text': '<i>dup</i>', 'color': 'gold'},
            {'heading': 'Edited', 'kind': 'note', 'text': 'The original printed text.',
             'color': 'purple'}],
        'specialEvents': [], 'prayerRequests': [],
        'flyers': [],
        'images': [
            {'page': 5, 'top': 100, 'left': 50, 'width': 400, 'height': 300,
             'image': None, 'caption': 'Freshly parsed caption.'},
            {'page': 7, 'top': 200, 'left': 50, 'width': 400, 'height': 300,
             'image': None, 'caption': 'Caption the old parse missed.'}],
        'notes': ['fresh-parse note (not adopted)'], 'dateISO': '2026-01-04'}
_m, _st = merge_guides(_cur, _frs)
assert _m['announcements'][0]['text'] == '<span class="fc-maroon">Same words</span> here.', \
    'canonically identical text adopts the fresh markup'
assert _m['announcements'][0]['color'] == 'maroon', 'heading accent adopted'
assert _m['announcements'][1]['text'] == 'dup', 'ambiguous canonical match left alone'
assert _m['announcements'][1]['color'] is None, 'ambiguous accent left alone'
assert _m['announcements'][2]['text'] == 'Rewritten by hand.', 'hand edit kept'
assert _m['announcements'][2]['color'] == 'blue', 'hand-set accent kept'
assert _m['order'][0]['body'][0]['text'] == 'Go in peace.  Amen.', \
    'whitespace-only drift still counts as canonically identical'
assert _m['flyers'] == [], 'page-image inventory follows the fresh conversion'
assert [im['caption'] for im in _m['images']] == \
    ['Hand-written caption.', 'Caption the old parse missed.'], \
    'operator captions win; fresh captions fill photos that had none'
assert [im['image'] for im in _m['images']] == [None, None], \
    'photo inventory (like flyers) follows the fresh conversion'
assert _st == {'texts': 2, 'accents': 1}, _st
assert any('refreshed from the printed PDF (hand edits kept)' in n for n in _m['notes'])
assert 'fresh-parse note (not adopted)' not in _m['notes']
_m2, _st2 = merge_guides(_cur, {'welcome': None, 'order': [], 'announcements': [],
                                'specialEvents': [], 'prayerRequests': [],
                                'flyers': [], 'dateISO': '2026-01-04'})
assert _st2 == {'texts': 0, 'accents': 0} and _m2['notes'] == [], \
    'a no-change merge adds no note'
assert _m2['announcements'] == _cur['announcements'], 'nothing to adopt → untouched'

# --- AI scan queue: durable markers, dedupe, worker outcomes, and restart
# rescan — exercised in-process against scratch dirs with run_aiscan stubbed
# (no key or network), so a redeploy provably pauses scans instead of losing
# them.
_qscratch = tempfile.mkdtemp(prefix='lwcc-aiscanq-')
_saved = {k: getattr(app_mod, k) for k in
          ('PUBLIC', 'QUEUE_DIR', 'AISCAN_QUEUE_DIR', 'run_aiscan', 'audit_log')}
try:
    app_mod.PUBLIC = os.path.join(_qscratch, 'public')
    app_mod.QUEUE_DIR = os.path.join(_qscratch, 'queue')
    app_mod.AISCAN_QUEUE_DIR = os.path.join(app_mod.QUEUE_DIR, 'aiscan')
    app_mod.audit_log = lambda entry: None
    for d in ('2026-01-04', '2026-01-11'):
        os.makedirs(os.path.join(app_mod.PUBLIC, d))
        json.dump({}, open(os.path.join(app_mod.PUBLIC, d, 'guide.json'), 'w'))

    assert app_mod.aiscan_workers() == 10, 'default concurrency is 10'
    app_mod.ENV['AISCAN_WORKERS'] = '3'
    assert app_mod.aiscan_workers() == 3
    app_mod.ENV['AISCAN_WORKERS'] = '99'
    assert app_mod.aiscan_workers() == 10, 'cap holds'
    del app_mod.ENV['AISCAN_WORKERS']

    assert app_mod.aiscan_enqueue('2026-01-04') is True
    assert app_mod.aiscan_enqueue('2026-01-04') is False, 'queued date deduped'
    assert os.path.exists(os.path.join(app_mod.AISCAN_QUEUE_DIR, '2026-01-04')), \
        'durable marker written — the request survives a restart'
    snap = app_mod.aiscan_snapshot()
    assert snap['waiting'] == 1 and snap['scanning'] == [], snap

    app_mod.run_aiscan = lambda d, agents=None: {'findings': [1, 2]}
    app_mod.aiscan_process_one(app_mod.AISCAN_Q.get())
    snap = app_mod.aiscan_snapshot()
    assert snap['jobs']['2026-01-04'] == {'status': 'ok', 'findings': 2}, snap
    assert not os.path.exists(os.path.join(app_mod.AISCAN_QUEUE_DIR, '2026-01-04')), \
        'marker cleared once the scan settles'
    assert app_mod.aiscan_enqueue('2026-01-04') is True, 're-scan allowed after done'
    app_mod.aiscan_process_one(app_mod.AISCAN_Q.get())   # settle it again

    # à la carte queueing: the agent subset rides the durable marker, and a
    # second request while the date still waits widens the pending run
    # instead of double-queueing (all three selected = the full bundle).
    assert app_mod.aiscan_agent_list(None) is None
    assert app_mod.aiscan_agent_list(['photos', 'article']) == \
        ['article', 'photos'], 'canonical order'
    assert app_mod.aiscan_agent_list(['article', 'verses', 'photos']) is None, \
        'the full bundle canonicalizes to None (= all)'
    assert app_mod.aiscan_enqueue('2026-01-04', ['photos']) is True
    _mk = os.path.join(app_mod.AISCAN_QUEUE_DIR, '2026-01-04')
    assert open(_mk).read() == 'photos', 'agent subset survives a restart'
    assert app_mod.aiscan_enqueue('2026-01-04', ['verses']) is False, \
        'still one queued run'
    assert app_mod.AISCAN_JOBS['2026-01-04']['agents'] == ['verses', 'photos']
    assert open(_mk).read() == 'verses,photos'
    _agent_runs = []
    app_mod.run_aiscan = lambda d, agents=None: \
        (_agent_runs.append((d, agents)), {'findings': []})[1]
    app_mod.aiscan_process_one(app_mod.AISCAN_Q.get())
    assert _agent_runs == [('2026-01-04', ['verses', 'photos'])], \
        'the widened subset reaches the scan'
    assert app_mod.aiscan_enqueue('2026-01-04', ['photos']) is True
    assert app_mod.aiscan_enqueue('2026-01-04') is False
    assert app_mod.AISCAN_JOBS['2026-01-04']['agents'] is None \
        and open(_mk).read() == '', 'a full-bundle request widens to all'
    app_mod.aiscan_process_one(app_mod.AISCAN_Q.get())   # settle it again

    def _boom(d, agents=None):
        raise RuntimeError('rate limited')
    app_mod.run_aiscan = _boom
    app_mod.aiscan_enqueue('2026-01-11')
    app_mod.aiscan_process_one(app_mod.AISCAN_Q.get())
    snap = app_mod.aiscan_snapshot()
    assert snap['jobs']['2026-01-11'] == {'status': 'failed', 'error': 'rate limited'}

    # restart simulation: markers on disk re-enqueue; stale markers (Sunday
    # unpublished meanwhile, junk names) are discarded.
    app_mod.AISCAN_JOBS.clear()
    while not app_mod.AISCAN_Q.empty():
        app_mod.AISCAN_Q.get()
    open(os.path.join(app_mod.AISCAN_QUEUE_DIR, '2026-01-11'), 'w').write('photos')
    open(os.path.join(app_mod.AISCAN_QUEUE_DIR, '1999-01-01'), 'w').close()
    open(os.path.join(app_mod.AISCAN_QUEUE_DIR, 'junk'), 'w').close()
    app_mod.aiscan_rescan()
    snap = app_mod.aiscan_snapshot()
    assert list(snap['jobs']) == ['2026-01-11'] and snap['waiting'] == 1, snap
    assert snap['jobs']['2026-01-11']['agents'] == ['photos'], \
        'the à la carte selection survives the restart'
    assert app_mod.AISCAN_Q.get() == '2026-01-11'
    assert sorted(os.listdir(app_mod.AISCAN_QUEUE_DIR)) == ['2026-01-11'], \
        'stale markers discarded, live one kept for the worker'

    # Aggregation: findings match across guides on (quote, current, proposed)
    # with markup/whitespace/case ignored; singletons don't form groups.
    def _f(fid, quote, status='open', fix=True):
        return {'id': fid, 'quote': quote, 'issue': 'recurring masthead',
                'current': 'announcement', 'proposed': 'discard',
                'confidence': 'high', 'status': status,
                'fix': ({'op': 'discard_announcement', 'orderIndex': None,
                         'blockIndex': None, 'annIndex': 0, 'heading': None}
                        if fix else None)}

    def _ev(fid, quote, status='open', note=None):
        return {'id': fid, 'quote': quote, 'issue': 'event misfiled',
                'current': 'announcement', 'proposed': 'event',
                'confidence': 'medium', 'status': status,
                **({'statusNote': note} if note else {}),
                'fix': {'op': 'announcement_to_event', 'orderIndex': None,
                        'blockIndex': None, 'annIndex': 1, 'eventIndex': None,
                        'heading': None}}
    for d, fs in (('2026-01-04', [_f('f1', 'LEISURE  WORLD community church'),
                                  _f('f2', 'one-off block', fix=False),
                                  _ev('f3', 'Concert this Sunday at 3 PM')]),
                  ('2026-01-11', [_f('f1', '<b>Leisure World</b> Community Church',
                                     status='dismissed'),
                                  _ev('f3', 'Church picnic next Saturday',
                                      status='skipped',
                                      note='quoted text not found')]),
                  ('2026-01-18', [_f('f1', 'Leisure World Community Church',
                                     status='applied')])):
        os.makedirs(os.path.join(app_mod.PUBLIC, d), exist_ok=True)
        open(os.path.join(app_mod.PUBLIC, d, 'index.html'), 'w').write('x')
        json.dump({'findings': fs},
                  open(os.path.join(app_mod.PUBLIC, d, 'aiscan.json'), 'w'))
    agg = app_mod.aiscan_aggregate()
    assert [g['kind'] for g in agg] == ['exact', 'similar'], agg
    assert [i['status'] for i in agg[0]['items']] == ['open', 'dismissed'], \
        'open findings lead, settled sink; singleton category excluded'
    assert [i['date'] for i in agg[0]['items']] == ['2026-01-04', '2026-01-11']
    assert not any(i['status'] == 'applied' for g in agg for i in g['items']), \
        'applied findings never reach the aggregate view'
    assert agg[0]['current'] == 'announcement' and agg[0]['proposed'] == 'discard'
    sim = agg[1]
    assert sim['op'] == 'announcement_to_event' and len(sim['items']) == 2, sim
    assert [i['status'] for i in sim['items']] == ['open', 'skipped'], \
        'skipped rows sort below open ones'
    assert sim['items'][1]['note'] == 'quoted text not found', \
        'skip reason carried to the aggregate view'
    assert {i['quote'] for i in sim['items']} == \
        {'Concert this Sunday at 3 PM', 'Church picnic next Saturday'}, \
        'varying-text findings grouped by error category, quotes carried'
    assert all(i['fixable'] for i in sim['items'])

    # run_aiscan runs all three agents in series — the classifier, the
    # scripture verse-number checker, and the photo verifier — and merges
    # their findings (distinct id prefixes) with summed usage; an agent
    # with nothing to read (None) merges nothing.
    _scanstubs = (aiscan.scan_guide, aiscan.scan_verses, aiscan.scan_photos)
    _had_key = 'ANTHROPIC_API_KEY' in app_mod.ENV
    try:
        app_mod.ENV['ANTHROPIC_API_KEY'] = 'test-key'
        aiscan.scan_guide = lambda g, k, model=None: {
            'model': 'm', 'summary': 'classes look right',
            'usage': {'input': 10, 'output': 4},
            'findings': [{'id': 'f1', 'status': 'open'}]}
        aiscan.scan_verses = lambda g, k, model=None: {
            'model': 'm', 'summary': 'one bare verse number',
            'usage': {'input': 7, 'output': 3},
            'findings': [{'id': 'v1', 'status': 'open'}]}
        _photo_dirs = []
        def _stub_photos(g, photo_dir, k, model=None):
            _photo_dirs.append(photo_dir)
            return {'model': 'm', 'summary': 'one sheet-music crop',
                    'usage': {'input': 5, 'output': 2},
                    'findings': [{'id': 'p1', 'status': 'open'}]}
        aiscan.scan_photos = _stub_photos
        merged = _saved['run_aiscan']('2026-01-04')
        assert [f['id'] for f in merged['findings']] == ['f1', 'v1', 'p1'], merged
        assert merged['usage'] == {'input': 22, 'output': 9}, merged
        assert merged['summary'] == \
            'classes look right — Scripture verses: one bare verse number' \
            ' — Photos: one sheet-music crop'
        assert _photo_dirs == [os.path.join(app_mod.PUBLIC, '2026-01-04')], \
            'the photo agent reads the published crops for that Sunday'
        aiscan.scan_verses = lambda g, k, model=None: None
        aiscan.scan_photos = lambda g, pd, k, model=None: None
        merged = _saved['run_aiscan']('2026-01-04')
        assert [f['id'] for f in merged['findings']] == ['f1'] \
            and merged['usage'] == {'input': 10, 'output': 4}, merged

        # à la carte: a photos-only run replaces p… findings and leaves the
        # other agents' findings — statuses included — and their stored
        # summaries/usage untouched; resolvedFindings ride along.
        json.dump({
            'findings': [{'id': 'f1', 'status': 'applied'},
                         {'id': 'v1', 'status': 'open'},
                         {'id': 'p1', 'status': 'dismissed'}],
            'agents': {
                'article': {'at': 'T0', 'summary': 'classes look right',
                            'usage': {'input': 10, 'output': 4}},
                'verses': {'at': 'T0', 'summary': 'one bare verse number',
                           'usage': {'input': 7, 'output': 3}},
                'photos': {'at': 'T0', 'summary': 'stale photo summary',
                           'usage': {'input': 99, 'output': 99}}},
            'resolvedFindings': [{'id': 'z9'}]},
            open(os.path.join(app_mod.PUBLIC, '2026-01-04', 'aiscan.json'), 'w'))

        def _no_call(*a, **k):
            raise AssertionError('unselected agent must not run')
        aiscan.scan_guide = aiscan.scan_verses = _no_call
        aiscan.scan_photos = lambda g, pd, k, model=None: {
            'model': 'm', 'summary': 'one sheet-music crop',
            'usage': {'input': 5, 'output': 2},
            'findings': [{'id': 'p1', 'status': 'open'}]}
        part = _saved['run_aiscan']('2026-01-04', ['photos'])
        assert [(pf['id'], pf['status']) for pf in part['findings']] == \
            [('f1', 'applied'), ('v1', 'open'), ('p1', 'open')], \
            'kept findings keep their statuses; photo findings replaced'
        assert part['summary'] == ('classes look right — Scripture verses: '
                                   'one bare verse number — Photos: '
                                   'one sheet-music crop'), part['summary']
        assert part['usage'] == {'input': 22, 'output': 9}, \
            'usage re-sums from the stored per-agent runs'
        assert part['agents']['article']['at'] == 'T0' \
            and part['agents']['photos']['at'] != 'T0', \
            'only the re-run agent gets a new timestamp'
        assert part['resolvedFindings'] == [{'id': 'z9'}]
    finally:
        aiscan.scan_guide, aiscan.scan_verses, aiscan.scan_photos = _scanstubs
        if not _had_key:
            app_mod.ENV.pop('ANTHROPIC_API_KEY', None)
finally:
    app_mod.AISCAN_JOBS.clear()
    for k, v in _saved.items():
        setattr(app_mod, k, v)
    shutil.rmtree(_qscratch, ignore_errors=True)

# --- re-convert batch meter: a batch is registered (with its size) before
# its jobs enqueue; jobs settle it as they finish, fail, or are cancelled;
# the queue snapshot reports it live and prunes it once fully settled.
app_mod.BATCHES['b1'] = {'total': 3, 'done': 0, 'failed': 0, 'cancelled': 0}
app_mod.batch_update('b1', done=1)
app_mod.batch_update('b1', done=1, failed=1)
app_mod.batch_update(None, done=1)        # plain uploads carry no batch
app_mod.batch_update('gone', done=1)      # a pruned/unknown id is a no-op
_snap = app_mod.queue_snapshot()
assert _snap['batches'] == [{'total': 3, 'done': 2, 'failed': 1, 'cancelled': 0}], _snap
assert app_mod.batch_meter_html(_snap['batches'][0]) == (
    'Re-converting: 2 of 3 done, 1 failed '
    '<progress max="3" value="2"></progress> ')
assert app_mod.batch_meter_html(
    {'total': 5, 'done': 4, 'merge': True, 'cancelled': 2}) == (
    'Refreshing (keep edits): 4 of 5 done, 2 cancelled '
    '<progress max="5" value="4"></progress> ')
app_mod.batch_update('b1', done=1)
assert app_mod.queue_snapshot()['batches'] == [], 'settled batch pruned'
assert not app_mod.BATCHES, 'nothing left behind'

# --- conversion workers: every core by default (the heavy work is
# subprocesses), capped at 4, .env override wins.
_os_cpu = os.cpu_count
try:
    os.cpu_count = lambda: 2
    assert app_mod.convert_workers() == 2, 'a 2-core droplet gets 2 workers'
    os.cpu_count = lambda: 16
    assert app_mod.convert_workers() == 4, 'capped at 4'
    app_mod.ENV['CONVERT_WORKERS'] = '3'
    assert app_mod.convert_workers() == 3, '.env override wins'
finally:
    os.cpu_count = _os_cpu
    app_mod.ENV.pop('CONVERT_WORKERS', None)

# --- durable re-convert queue: each queued Sunday leaves a marker that a
# startup rescan resumes (as a fresh batch, so the meter has a denominator);
# markers for since-unpublished Sundays and junk names are ignored/cleaned.
_rscratch = tempfile.mkdtemp(prefix='lwcc-reconvq-')
_saved = {k: getattr(app_mod, k) for k in
          ('PUBLIC', 'QUEUE_DIR', 'RECONVERT_QUEUE_DIR', 'audit_log')}
try:
    app_mod.PUBLIC = os.path.join(_rscratch, 'public')
    app_mod.QUEUE_DIR = os.path.join(_rscratch, 'queue')
    app_mod.RECONVERT_QUEUE_DIR = os.path.join(app_mod.QUEUE_DIR, 'reconvert')
    app_mod.audit_log = lambda entry: None
    os.makedirs(os.path.join(app_mod.PUBLIC, '2026-02-01'))
    open(os.path.join(app_mod.PUBLIC, '2026-02-01', 'source.pdf'), 'wb').write(b'%PDF-')
    os.makedirs(app_mod.RECONVERT_QUEUE_DIR)
    json.dump({'merge': True}, open(
        os.path.join(app_mod.RECONVERT_QUEUE_DIR, '2026-02-01'), 'w'))
    json.dump({}, open(
        os.path.join(app_mod.RECONVERT_QUEUE_DIR, '2026-03-01'), 'w'))  # no source
    open(os.path.join(app_mod.RECONVERT_QUEUE_DIR, 'junk-name'), 'w').close()
    app_mod.rescan_reconverts()
    assert not os.path.exists(os.path.join(
        app_mod.RECONVERT_QUEUE_DIR, '2026-03-01')), 'sourceless marker cleaned'
    assert os.path.exists(os.path.join(
        app_mod.RECONVERT_QUEUE_DIR, '2026-02-01')), 'live marker kept until settled'
    _jid = app_mod.CONVERT_Q.get_nowait()
    _job = app_mod.JOBS[_jid]
    assert _job['keep'] and _job['merge'] and _job['dateOverride'] == '2026-02-01', \
        'resumed job carries merge + pinned date'
    assert _job['file'] == '2026-02-01/source.pdf' and _job.get('batch')
    assert app_mod.BATCHES[_job['batch']]['total'] == 1, 'resumed batch metered'
    assert app_mod.CONVERT_Q.empty(), 'junk marker never enqueued'
finally:
    app_mod.JOBS.clear()
    app_mod.BATCHES.clear()
    for k, v in _saved.items():
        setattr(app_mod, k, v)
    shutil.rmtree(_rscratch, ignore_errors=True)

# --- the account store is written by two processes: the app (many threads)
# and the `lwcc invite|user-remove|invite-revoke` CLI. Every write replaces
# the whole file, so a mutation that read the store before another one saved
# would erase it — a sign-in restoring the account a `user-remove` had just
# revoked. Each mutation therefore takes an OS-level lock across its whole
# load-modify-save, and hashing is bounded because scrypt is memory-hard and
# the pages that hash are public.
import lwccauth as auth_mod  # noqa: E402

_HOLD_LOCK = (
    'import fcntl, os, sys, time\n'
    'fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)\n'
    'fcntl.flock(fd, fcntl.LOCK_EX)\n'
    'open(sys.argv[2], "w").close()\n'          # tell the parent we hold it
    'time.sleep(1.0)\n')

_ascratch = tempfile.mkdtemp(prefix='lwcc-auth-')
_asaved = (auth_mod.ROOT, auth_mod.USERS_FILE, auth_mod.LOCK_FILE)
try:
    auth_mod.ROOT = _ascratch
    auth_mod.USERS_FILE = os.path.join(_ascratch, 'users.json')
    auth_mod.LOCK_FILE = os.path.join(_ascratch, '.users.json.lock')

    _inv = auth_mod.create_invite('someone@example.com', role='admin')
    _sid, _u = auth_mod.redeem_invite(_inv['token'], 'a long enough password',
                                      'a long enough password')
    assert _u['role'] == 'admin' and auth_mod.session_user(_sid)

    # Another process holding the lock blocks a mutation here until it lets
    # go: the app waits for the CLI rather than racing it to the last write.
    _ready = os.path.join(_ascratch, 'held')
    _holder = subprocess.Popen([sys.executable, '-c', _HOLD_LOCK,
                                auth_mod.LOCK_FILE, _ready])
    try:
        for _ in range(200):
            if os.path.exists(_ready):
                break
            time.sleep(0.02)
        assert os.path.exists(_ready), 'the other process never took the lock'
        _t0 = time.monotonic()
        auth_mod.create_invite('later@example.com')
        _waited = time.monotonic() - _t0
        assert _waited > 0.3, \
            f'the mutation did not wait for the other process ({_waited:.2f}s)'
    finally:
        _holder.wait(timeout=15)
    _store = auth_mod.load()
    assert len(_store['sessions']) == 1 and len(_store['invites']) == 1, \
        'both writes survive — neither snapshot erased the other'

    # Verifying a password and opening a session for it are one transaction.
    # A reset landing between them would otherwise hand a fresh session to
    # someone logging in with the password the reset just replaced — exactly
    # the eviction the reset exists for. Forced here by resetting from
    # inside the password check, which is the whole of the race window.
    _reset = auth_mod.create_invite('someone@example.com', reset=True)
    _real_check = auth_mod.check_password
    _after = []

    def _check_then_reset(password, stored):
        ok = _real_check(password, stored)
        auth_mod.check_password = _real_check        # fire once
        _after.append(auth_mod.redeem_invite(
            _reset['token'], 'the replacement password',
            'the replacement password')[0])
        return ok

    auth_mod.check_password = _check_then_reset
    try:
        _sid2, _u2 = auth_mod.login('someone@example.com',
                                    'a long enough password')
    finally:
        auth_mod.check_password = _real_check
    assert _u2 is None and _sid2 is None, \
        'a login that verified the pre-reset password must not open a session'
    assert auth_mod.session_user(_sid) is None, 'the reset evicted the old one'
    assert len(auth_mod.load()['sessions']) == 1 \
        and auth_mod.session_user(_after[0]), \
        'only the session the reset itself opened is left'
    assert auth_mod.login('someone@example.com', 'a long enough password') \
        == (None, None), 'and the old password is simply dead now'

    # A store that is present and unreadable is damage, not emptiness. Every
    # save writes the file whole, so treating a bad parse as "no accounts"
    # would let the next mutation replace a damaged file that still holds
    # every account with a blank one that holds none — destroying what the
    # operator needs in order to repair it.
    _intact = open(auth_mod.USERS_FILE, 'rb').read()
    with open(auth_mod.USERS_FILE, 'w') as _fh:
        _fh.write('{"users": {"a@b.co": ')                # truncated by hand
    try:
        auth_mod.load()
        raise AssertionError('a damaged store must not read as an empty one')
    except auth_mod.StoreError as _e:
        assert _e.status == 503 and 'not valid JSON' in str(_e)
    for _op in (lambda: auth_mod.create_invite('x@example.com'),
                lambda: auth_mod.destroy_session('whatever'),
                lambda: auth_mod.remove_user('someone@example.com')):
        try:
            _op()
            raise AssertionError('a mutation on a damaged store must refuse')
        except auth_mod.StoreError:
            pass
    assert open(auth_mod.USERS_FILE, 'rb').read() == b'{"users": {"a@b.co": ', \
        'the damaged file is left exactly as it was'
    with open(auth_mod.USERS_FILE, 'wb') as _fh:
        _fh.write(_intact)
    assert auth_mod.load()['users'], 'repairing the file brings it all back'

    # A section of the wrong type is damage in the same way: valid JSON, but
    # defaulting it to {} would let the next write save "no users at all"
    # over accounts that are still in the file.
    for _bad in ('{"users": null, "invites": {}, "sessions": {}}',
                 '{"users": [], "invites": {}, "sessions": {}}',
                 '{"users": {}, "invites": "nope", "sessions": {}}'):
        with open(auth_mod.USERS_FILE, 'w') as _fh:
            _fh.write(_bad)
        try:
            auth_mod.load()
            raise AssertionError(f'a malformed section must not be cleared: {_bad}')
        except auth_mod.StoreError as _e:
            assert 'not a JSON object' in _e.detail, _e.detail
        try:
            auth_mod.create_invite('x@example.com')
            raise AssertionError('and a mutation must refuse')
        except auth_mod.StoreError:
            pass
        assert open(auth_mod.USERS_FILE).read() == _bad, 'left as found'
    with open(auth_mod.USERS_FILE, 'wb') as _fh:
        _fh.write(_intact)

    # Records inside a section get the same treatment, and for a sharper
    # reason: reading a field off a malformed one raises AttributeError or
    # ValueError, which main() does not catch — a hand edit leaving one
    # session as `null` took the whole site down at startup, public guides
    # and all, instead of the admin area answering 503.
    for _bad in ('{"users":{},"invites":{"tok":"bad"},"sessions":{}}',
                 '{"users":{},"invites":{},"sessions":{"sid":null}}',
                 '{"users":{"a@b.co":null},"invites":{},"sessions":{}}',
                 '{"users":{},"invites":{"tok":{"expires":"soon"}},"sessions":{}}',
                 '{"users":{},"invites":{},"sessions":{"sid":{"created":null}}}',
                 # A live session whose email is unhashable: `email in users`
                 # raised TypeError, which is not a StoreError, so it killed
                 # the process at startup rather than answering 503. (An
                 # expired stamp short-circuits before the membership test,
                 # so the stamp here has to be a live one.)
                 '{"users":{},"invites":{},'
                 '"sessions":{"sid":{"email":[],"created":9999999999}}}',
                 '{"users":{},"invites":{},'
                 '"sessions":{"sid":{"email":{"a":1},"created":9999999999}}}',
                 # A number is not enough: JSON admits 1e999, which parses as
                 # inf and outlives every expiry check, so a seven-day link
                 # becomes permanent. NaN is the mirror image — it compares
                 # false against everything, so the record is pruned as though
                 # expired and deleted by the next save.
                 '{"users":{},"invites":{"tok":{"expires":1e999}},"sessions":{}}',
                 '{"users":{},"invites":{"tok":{"expires":NaN}},"sessions":{}}',
                 '{"users":{},"invites":{"tok":{"expires":Infinity}},"sessions":{}}'):
        with open(auth_mod.USERS_FILE, 'w') as _fh:
            _fh.write(_bad)
        try:
            auth_mod.load()
            raise AssertionError(f'a malformed record must not slip through: {_bad}')
        except auth_mod.StoreError:
            pass
        assert open(auth_mod.USERS_FILE).read() == _bad, 'left as found'
    with open(auth_mod.USERS_FILE, 'wb') as _fh:
        _fh.write(_intact)

    # Secrets never begin with '-' or '_': token_urlsafe's alphabet includes
    # both, and a leading dash makes the value look like an option to
    # argparse — `lwcc invite-revoke <token>` failed outright on about one
    # token in thirty-two, which is the kind of bug that shows up as "the CLI
    # is broken sometimes".
    for _ in range(400):
        assert auth_mod.new_token()[:1] not in ('-', '_')
    # And a link already issued with a leading dash still revokes. Run the
    # scratch copy: the CLI keys its store off its own path, and the repo's
    # own directory is not a scratch dir.
    shutil.copyfile(os.path.join(ROOT, 'lwccauth.py'),
                    os.path.join(_ascratch, 'lwccauth.py'))
    _r = subprocess.run([sys.executable, os.path.join(_ascratch, 'lwccauth.py'),
                         'invite-revoke', '-notarealtoken'],
                        capture_output=True, text=True)
    assert 'No such pending link' in _r.stderr, (_r.returncode, _r.stderr)
    assert 'usage:' not in _r.stderr, 'a dashed token is a value, not an option'

    # And a shape none of those checks anticipated is damage too, rather
    # than an exception of some other type reaching main() — which catches
    # StoreError alone, and would exit.
    with open(auth_mod.USERS_FILE, 'w') as _fh:
        _fh.write('{"users":{},"invites":{},"sessions":{"sid":{"created":'
                  '[1,2],"email":"a@b.co"}}}')
    try:
        auth_mod.load()
        raise AssertionError('an unanticipated shape must still be StoreError')
    except auth_mod.StoreError:
        pass
    with open(auth_mod.USERS_FILE, 'wb') as _fh:
        _fh.write(_intact)

    # The password minimum is a boundary, so pin it rather than the number:
    # one character under is refused, exactly the minimum is accepted.
    assert auth_mod.password_problem('x' * (auth_mod.MIN_PASSWORD - 1))
    assert auth_mod.password_problem('x' * auth_mod.MIN_PASSWORD) is None
    assert auth_mod.password_problem('x' * auth_mod.MIN_PASSWORD, 'mismatch')

    # An address is attacker-supplied on the sign-in form and on an open
    # invite link, so its length is bounded and not only its shape.
    assert auth_mod.valid_email('office@example.com')
    assert not auth_mod.valid_email('a' * 250 + '@example.com')
    try:
        auth_mod.create_invite('a' * 250 + '@example.com')
        raise AssertionError('an over-long address must be refused')
    except auth_mod.AuthError:
        pass

    # A section that is simply absent is not damage — an older store, or one
    # written by hand — and still defaults.
    with open(auth_mod.USERS_FILE, 'w') as _fh:
        _fh.write('{"users": {}}')
    assert auth_mod.load() == {'users': {}, 'invites': {}, 'sessions': {}}
    with open(auth_mod.USERS_FILE, 'wb') as _fh:
        _fh.write(_intact)

    # A *missing* file is the other thing entirely — a fresh install.
    os.rename(auth_mod.USERS_FILE, auth_mod.USERS_FILE + '.away')
    assert auth_mod.load() == {'users': {}, 'invites': {}, 'sessions': {}}
    os.rename(auth_mod.USERS_FILE + '.away', auth_mod.USERS_FILE)

    # Password hashing is bounded. scrypt is memory-hard by design (~16 MB a
    # go) and /admin/login is public with a thread per connection, so without
    # a cap a burst of wrong passwords is gigabytes of transient allocation
    # against a 200 MB process ceiling — an attacker restarting the app.
    assert auth_mod.MAX_CONCURRENT_HASHES <= 8, 'the cap is a cap'
    for _ in range(auth_mod.MAX_CONCURRENT_HASHES):
        assert auth_mod.HASH_SLOTS.acquire(timeout=5)
    _hashed = []
    _th = threading.Thread(
        target=lambda: _hashed.append(auth_mod.hash_password('x' * 12)))
    _th.start()
    _th.join(0.4)
    assert _th.is_alive() and not _hashed, \
        'a hash beyond the cap waits for a slot instead of allocating'
    for _ in range(auth_mod.MAX_CONCURRENT_HASHES):
        auth_mod.HASH_SLOTS.release()
    _th.join(20)
    assert _hashed and not _th.is_alive(), 'and runs once one frees up'
finally:
    auth_mod.ROOT, auth_mod.USERS_FILE, auth_mod.LOCK_FILE = _asaved
    shutil.rmtree(_ascratch, ignore_errors=True)


PORT = 8972
BASE = f'http://127.0.0.1:{PORT}'
ADMIN_PW = 'a good long password'
STAFF_PW = 'office password 1'

# Run the app from a scratch copy so the repo's public/, .env and users.json
# are untouched. No accounts are seeded: the app starts with nobody able to
# sign in, which is what a fresh install looks like, and the first account is
# minted through the CLI below exactly as an operator would.
scratch = tempfile.mkdtemp(prefix='lwcc-app-test-')
for name in ('app.py', 'lwccauth.py', 'wgconvert', 'config', 'assets', 'template'):
    src = os.path.join(ROOT, name)
    dst = os.path.join(scratch, name)
    if os.path.isdir(src):
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns('__pycache__'))
    else:
        shutil.copyfile(src, dst)
with open(os.path.join(scratch, '.env'), 'w') as fh:
    fh.write(f'SITE_URL={BASE}\n')      # invite links point at this instance

proc = subprocess.Popen(
    [sys.executable, os.path.join(scratch, 'app.py'), '--port', str(PORT)],
    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None                      # keep 3xx visible (login/logout flows)


OPENER = urllib.request.build_opener(NoRedirect)
LAST = {}                                # headers of the most recent response


def req(path, data=None, headers=None, method=None):
    r = urllib.request.Request(BASE + path, data=data, headers=headers or {}, method=method)
    try:
        with OPENER.open(r, timeout=60) as resp:
            LAST['headers'] = resp.headers
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        LAST['headers'] = e.headers
        return e.code, e.read()


def login(email, password, nxt='/admin'):
    return req('/admin/login', method='POST',
               data=urllib.parse.urlencode({'email': email, 'password': password,
                                            'next': nxt}).encode(),
               headers={'Content-Type': 'application/x-www-form-urlencoded'})


def redeem(token, password, confirm=None, email=None):
    form = {'password': password,
            'confirm': password if confirm is None else confirm}
    if email:
        form['email'] = email
    return req(f'/invite/{token}', method='POST',
               data=urllib.parse.urlencode(form).encode(),
               headers={'Content-Type': 'application/x-www-form-urlencoded'})


def cookie_of(headers):
    """The session cookie from a 303, as a browser would send it back."""
    return {'Cookie': (headers.get('Set-Cookie') or '').split(';', 1)[0]}


def users_api(op, cookie, **kw):
    return req('/api/users', data=json.dumps({'op': op, **kw}).encode(),
               headers={**cookie, 'Content-Type': 'application/json'})


import re as re_mod  # noqa: E402
import subprocess as sp_mod  # noqa: E402


def cli(*args):
    """The account side of the lwcc CLI, run the way the operator does — it
    is what mints the first admin, and the only way back in if nobody can
    sign in."""
    r = sp_mod.run([sys.executable, os.path.join(scratch, 'lwccauth.py'), *args],
                   capture_output=True, text=True)
    assert r.returncode == 0, (args, r.stdout, r.stderr)
    return r.stdout


def invite_token(text):
    m = re_mod.search(r'/invite/([A-Za-z0-9_-]+)', text)
    assert m, f'no invite link in: {text!r}'
    return m.group(1)
NODE = shutil.which('node')
SCRIPT_RE = re_mod.compile(
    rb'<script(?![^>]*type="application/json")[^>]*>(.*?)</script>', re_mod.S)


def check_page_js(body, label):
    """Syntax-check every inline <script> with node — Python string escaping
    has silently broken page JS before (a \\' in a template collapsed to a
    bare quote), and plain HTTP assertions can't see that."""
    if not NODE:
        print(f'  (node not installed — JS syntax check skipped for {label})',
              file=sys.stderr)
        return
    for m in SCRIPT_RE.finditer(body):
        src = m.group(1)
        if not src.strip():
            continue
        with tempfile.NamedTemporaryFile(suffix='.js', delete=False) as fh:
            fh.write(src)
        try:
            r = sp_mod.run([NODE, '--check', fh.name],
                           capture_output=True, text=True)
            assert r.returncode == 0, \
                f'{label}: inline JS fails to parse:\n{r.stderr}'
        finally:
            os.unlink(fh.name)


try:
    for _ in range(50):                      # wait for startup
        try:
            status, _ = req('/healthz')
            if status == 200:
                break
        except OSError:
            time.sleep(0.1)
    else:
        raise AssertionError('app did not start')

    # Nothing published yet: / falls through to 404, archive is empty.
    status, body = req('/archive')
    assert status == 200 and b'Nothing published yet' in body

    # A fresh install admits nobody: there is no shared token and no
    # bootstrap password, so the gate says how to mint the first account
    # rather than pretending one exists.
    status, body = req('/admin')
    assert status == 401 and b'Sign in' in body and b'name="password"' in body \
        and b'name="email"' in body
    assert b'no accounts yet' in body.lower() and b'lwcc invite --admin' in body
    assert b'Publish Worship Guides' not in body
    assert 'no-store' in (LAST['headers'].get('Cache-Control') or '')
    assert not os.path.exists(os.path.join(scratch, 'users.json'))

    # The first account: minted from the CLI, and it does not exist until
    # the link is redeemed — the password is chosen by whoever opens it, so
    # it never passes through the person who issued the invite.
    out = cli('invite', '--admin', '--for', 'Boss@Example.com')
    assert BASE + '/invite/' in out, 'SITE_URL points links at this instance'
    admin_invite = invite_token(out)
    status, body = login('boss@example.com', ADMIN_PW)
    assert status == 401, 'an unredeemed invite is not an account'

    status, body = req(f'/invite/{admin_invite}')
    assert status == 200 and b'Set up your account' in body \
        and b'boss@example.com' in body, 'the link is pinned to the invited address'
    check_page_js(body, '/invite')

    status, body = req('/invite/nosuchtoken-nosuchtoken')
    assert status == 410, 'an unknown link is gone, not a sign-in prompt'

    status, body = redeem(admin_invite, 'short')
    assert status == 400 \
        and f'at least {auth_mod.MIN_PASSWORD}'.encode() in body, \
        'weak password refused'
    status, body = redeem(admin_invite, ADMIN_PW, confirm='something else')
    assert status == 400 and b'do not match' in body

    status, body = redeem(admin_invite, ADMIN_PW)
    assert status == 303 and LAST['headers'].get('Location') == '/admin', (status, body)
    setc = LAST['headers'].get('Set-Cookie') or ''
    assert 'wg_session=' in setc and 'HttpOnly' in setc and 'SameSite=Lax' in setc \
        and 'Max-Age=15552000' in setc, setc
    COOKIE = cookie_of(LAST['headers'])

    status, body = redeem(admin_invite, ADMIN_PW)
    assert status == 410, 'an invite link works exactly once'
    status, body = req(f'/invite/{admin_invite}')
    assert status == 410, 'and its page goes with it'

    status, body = req('/admin', headers=COOKIE)
    assert status == 200 and b'Publish Worship Guides' in body and b'multiple' in body
    assert b'name="token"' not in body, 'no token field anywhere anymore'
    assert b'boss@example.com' in body, 'the panel says who is signed in'
    assert 'no-store' in (LAST['headers'].get('Cache-Control') or '')
    assert oct(os.stat(os.path.join(scratch, 'users.json')).st_mode & 0o777) == '0o600', \
        'users.json is readable only by the app'

    # Sign-in is email + password. The address is case-insensitive, a wrong
    # password is refused, and an off-site "next" is ignored in favor of
    # /admin so the form cannot bounce a visitor away.
    status, body = login('boss@example.com', 'not the password')
    assert status == 401 and b'Wrong email or password' in body
    status, body = login('nobody@example.com', ADMIN_PW)
    assert status == 401 and b'Wrong email or password' in body, \
        'an unknown address is refused the same way as a wrong password'
    status, body = login('BOSS@EXAMPLE.COM', ADMIN_PW, nxt='https://evil.example/')
    assert status == 303 and LAST['headers'].get('Location') == '/admin', (status, body)
    COOKIE2 = cookie_of(LAST['headers'])     # the same account, a second browser
    status, body = login('boss@example.com', ADMIN_PW, nxt='/admin/history')
    assert status == 303 and LAST['headers'].get('Location') == '/admin/history'
    assert req('/admin', headers=cookie_of(LAST['headers']))[0] == 200

    # A staff account, invited from the panel the way the church office is.
    status, body = users_api('invite', COOKIE, email='Office@Example.com',
                             role='staff')
    assert status == 200, (status, body)
    staff_invite = invite_token(json.loads(body)['url'])
    status, body = redeem(staff_invite, STAFF_PW)
    assert status == 303, (status, body)
    STAFF = cookie_of(LAST['headers'])
    status, body = users_api('invite', COOKIE, email='office@example.com')
    assert status == 409 and b'already has an account' in body, \
        'inviting an address that already has an account is refused'

    with open(SAMPLE, 'rb') as fh:
        pdf = fh.read()

    # No session, no upload — and the header token the shared-token era used
    # is not a credential any more.
    status, body = req('/api/upload', data=pdf,
                       headers={'Content-Type': 'application/pdf'})
    assert status == 401, (status, body)
    status, body = req('/api/upload', data=pdf,
                       headers={'X-Upload-Token': 'test-token-123',
                                'Content-Type': 'application/pdf'})
    assert status == 401, 'the old X-Upload-Token header authenticates nothing'

    status, body = req('/api/upload?sync=1', data=b'%PDF-not really',
                       headers={**COOKIE, 'Content-Type': 'application/pdf'})
    assert status == 422, (status, body)

    status, body = req('/api/upload', data=b'hello',
                       headers={**COOKIE, 'Content-Type': 'application/pdf'})
    assert status == 400, (status, body)

    # The real upload converts and publishes (?sync=1: result inline).
    # Uploading is staff work, so it goes up on the staff session.
    status, body = req('/api/upload?sync=1', data=pdf,
                       headers={**STAFF, 'Content-Type': 'application/pdf'})
    assert status == 200, (status, body)
    data = json.loads(body)
    assert data['ok'] and data['dateISO'] == '2026-08-02' and data['warnings'] == [], data
    assert data.get('notes') == [], 'responses carry the informational tier too'
    assert data['replaced'] is False, data

    # Re-uploading the same Sunday overwrites in place and says so. The
    # session cookie authenticates API calls just like the header does.
    status, body = req('/api/upload?sync=1', data=pdf,
                       headers={**COOKIE, 'Content-Type': 'application/pdf'})
    assert status == 200, (status, body)
    assert json.loads(body)['replaced'] is True

    # Default (no ?sync=1): the bytes are accepted immediately, conversion
    # runs from the server-side queue, progress is pollable, and the result
    # still reaches uploads.log. The status endpoint is gated like uploads.
    status, body = req('/api/upload', data=pdf,
                       headers={**COOKIE, 'Content-Type': 'application/pdf',
                                'X-Filename': 'WG_async.pdf'})
    assert status == 200, (status, body)
    j = json.loads(body)
    assert j['ok'] and j.get('queued') and j.get('id'), j
    jid = j['id']
    status, body = req('/api/status?ids=' + jid)
    assert status == 401, 'status endpoint gated'
    js = None
    for _ in range(240):
        status, body = req('/api/status?ids=' + jid, headers=COOKIE)
        assert status == 200, (status, body)
        js = json.loads(body)['jobs'][jid]
        if js['status'] in ('ok', 'warned', 'failed'):
            break
        time.sleep(0.5)
    assert js and js['status'] == 'ok' and js['dateISO'] == '2026-08-02', js
    assert js['replaced'] is True and js['warnings'] == [], js
    assert not os.listdir(os.path.join(scratch, 'queue')), 'spool emptied after success'
    snap = json.loads(body)['queue']
    assert snap['waiting'] == 0 and snap['converting'] == [], \
        'status responses carry a live queue snapshot'

    # An explicit ?date= pins publishing regardless of what the PDF says
    # (memorial programs whose printed dates are not the service date).
    status, body = req('/api/upload?sync=1&date=2020-01-05', data=pdf,
                       headers={**COOKIE, 'Content-Type': 'application/pdf'})
    assert status == 200, (status, body)
    d = json.loads(body)
    assert d['ok'] and d['dateISO'] == '2020-01-05', d
    assert os.path.exists(os.path.join(scratch, 'public', '2020-01-05', 'index.html'))
    status, body = req('/api/upload?sync=1&date=Jan-5', data=pdf,
                       headers={**COOKIE, 'Content-Type': 'application/pdf'})
    assert status == 400, 'malformed override rejected'

    # --- the AI scanner is gone from the web -------------------------------
    # Its machinery is kept in app.py (and exercised in-process above), but
    # nothing reaches it over HTTP any more: every route it had is a 404,
    # signed in or not, and the admin page carries no trace of it.
    for path in ('/admin/aiscan', '/admin/aiscan/2026-08-02'):
        assert req(path, headers=COOKIE)[0] == 404, path
        assert req(path)[0] == 404, f'{path} is not even a sign-in prompt'
    for path in ('/api/aiscan', '/api/aiscan-apply'):
        status, body = req(path, data=json.dumps({'date': '2026-08-02'}).encode(),
                           headers={**COOKIE, 'Content-Type': 'application/json'})
        assert status == 404, (path, status, body)
    assert req('/api/aiscan-status', headers=COOKIE)[0] == 404
    status, body = req('/admin', headers=COOKIE)
    assert b'aiscan' not in body.lower() and b'AI scan' not in body, \
        'no scanner card, per-row link, badge or JS left on the admin page'

    # --- roles: the maintenance tools are the admin's ----------------------
    # Two enforcement points, deliberately. First: staff are never handed a
    # button the API would refuse.
    status, body = req('/admin', headers=STAFF)
    assert status == 200 and b'Publish Worship Guides' in body, (status, body)
    assert b'office@example.com' in body and b'/admin/users' not in body, \
        'staff see who they are, not the people page'
    assert b'Published Sundays' in body and b'/admin/edit/2026-08-02' in body, \
        'staff still get the panel and the editor'
    for absent in (b"adminAction(this, 'unpublish'", b"adminAction(this, 'rerender'",
                   b"adminAction(this, 'reconvert'", b'id="rerenderall"',
                   b'id="reconverteverything"', b'id="refresheverything"',
                   b'id="clearreconverts"'):
        assert absent not in body, (absent, 'admin-only control rendered for staff')
    status, body = req('/admin', headers=COOKIE)
    assert b"adminAction(this, 'unpublish'" in body and b'id="rerenderall"' in body, \
        'the same panel, for an admin, has them'

    # Second: the API refuses them whatever the page rendered — and nothing
    # on disk moves when it does.
    guard_page = os.path.join(scratch, 'public', '2026-08-02', 'index.html')
    guard_guide = os.path.join(scratch, 'public', '2026-08-02', 'guide.json')
    before = {f: open(f, 'rb').read() for f in (guard_page, guard_guide)}
    published_before = sorted(os.listdir(os.path.join(scratch, 'public')))
    for path, payload in (('/api/rerender', {'date': '2026-08-02'}),
                          ('/api/reconvert', {'date': '2026-08-02'}),
                          ('/api/reconvert-merge', {'date': '2026-08-02'}),
                          ('/api/unpublish', {'date': '2026-08-02'}),
                          ('/api/rerender-all', {}),
                          ('/api/reconvert-batch', {'dates': ['2026-08-02']}),
                          ('/api/reconvert-clear', {}),
                          ('/api/users', {'op': 'invite', 'email': 'x@example.com'})):
        status, body = req(path, data=json.dumps(payload).encode(),
                           headers={**STAFF, 'Content-Type': 'application/json'})
        assert status == 403 and b'admin role required' in body, (path, status, body)
    for f, was in before.items():
        assert open(f, 'rb').read() == was, (f, 'refused call changed the file')
    assert sorted(os.listdir(os.path.join(scratch, 'public'))) == published_before, \
        'a refused unpublish set nothing aside'

    # Staff work is staff work: review, save and retry all go through.
    status, body = req('/api/review', data=json.dumps({'date': '2026-08-02'}).encode(),
                       headers={**STAFF, 'Content-Type': 'application/json'})
    assert status == 200 and json.loads(body)['ok'], (status, body)

    # The people page: admins only, and staff cannot mint an invite by
    # calling the API directly either (covered by the 403 sweep above).
    status, body = req('/admin/users', headers=STAFF)
    assert status == 403 and b'Administrators only' in body, (status, body)
    status, body = req('/admin/users')
    assert status == 401 and b'Sign in' in body, 'the people page is gated too'
    status, body = req('/admin/users', headers=COOKIE)
    assert status == 200 and b'boss@example.com' in body \
        and b'office@example.com' in body, (status, body)
    assert b'Invite someone' in body and b'(you)' in body

    # A pending link shows on the page and the CLI can revoke it.
    status, body = users_api('invite', COOKIE, email='temp@example.com',
                             role='staff')
    assert status == 200, (status, body)
    temp_tok = json.loads(body)['token']
    status, body = req('/admin/users', headers=COOKIE)
    assert temp_tok.encode() in body, 'pending link listed for copying'
    check_page_js(body, '/admin/users')
    assert req(f'/invite/{temp_tok}')[0] == 200
    assert 'temp@example.com' in cli('users'), 'the CLI sees the same store'
    cli('invite-revoke', temp_tok)
    assert req(f'/invite/{temp_tok}')[0] == 410, 'a revoked link is dead'
    status, body = req('/admin/users', headers=COOKIE)
    assert temp_tok.encode() not in body

    # Password reset: same one-time-link mechanism, pinned to an account.
    # Redeeming it kills that account's other sessions and its old password.
    status, body = users_api('reset', COOKIE, email='office@example.com')
    assert status == 200, (status, body)
    reset_tok = invite_token(json.loads(body)['url'])
    status, body = req(f'/invite/{reset_tok}')
    assert status == 200 and b'Choose a new password' in body
    assert req('/admin', headers=STAFF)[0] == 200, 'still signed in until it is used'
    status, body = redeem(reset_tok, 'a different office password')
    assert status == 303, (status, body)
    STAFF = cookie_of(LAST['headers'])
    assert req('/admin', headers=STAFF)[0] == 200, 'redeeming signs that browser in'
    assert login('office@example.com', STAFF_PW)[0] == 401, 'the old password is dead'
    assert login('office@example.com', 'a different office password')[0] == 303

    # Sessions are server-side, so removing an account signs it out
    # everywhere at once — and an admin cannot remove themselves.
    status, body = users_api('remove', COOKIE, email='boss@example.com')
    assert status == 400 and b'your own account' in body, (status, body)
    status, body = users_api('remove', COOKIE, email='office@example.com')
    assert status == 200, (status, body)
    assert req('/admin', headers=STAFF)[0] == 401, \
        'a removed account is signed out of every browser it held'
    assert login('office@example.com', 'a different office password')[0] == 401
    assert 'office@example.com' not in cli('users')

    # The second browser of the surviving admin is untouched by all of that.
    assert req('/admin', headers=COOKIE2)[0] == 200

    # An oversized address costs no scrypt (no password is even needed to
    # reach the audit line) and lands in a log nothing rotates, so what gets
    # recorded is bounded.
    _log_path = os.path.join(scratch, 'uploads.log')
    _before = os.path.getsize(_log_path)
    status, body = req(
        '/admin/login', method='POST',
        data=urllib.parse.urlencode({'email': 'a' * 3000 + '@x.com'}).encode(),
        headers={'Content-Type': 'application/x-www-form-urlencoded'})
    assert status == 401, (status, body[:120])
    _grew = os.path.getsize(_log_path) - _before
    assert _grew < 600, f'one bad sign-in wrote {_grew} bytes of log'
    _last = json.loads(open(_log_path).read().rstrip().rsplit('\n', 1)[-1])
    assert _last['action'] == 'login' and not _last['ok']
    assert len(_last['email']) <= 254, len(_last['email'])

    # The scanner is dormant, and that has to hold for its artifacts too: a
    # published Sunday's directory is the static root, so an aiscan.json left
    # in one from before is served by name unless it is denied.
    with open(os.path.join(scratch, 'public', '2026-08-02', 'aiscan.json'),
              'w') as fh:
        json.dump({'findings': [{'quote': 'left over from the scanner'}]}, fh)
    # Denied by the name the static handler resolves, not the one in the
    # request line: it percent-decodes and normalizes before opening a file,
    # so matching the raw target is a rule that %69 walks straight around.
    for _enc in ('/2026-08-02/aiscan.json',
                 '/2026-08-02/a%69scan.json',
                 '/2026-08-02/aiscan%2ejson',
                 '/2026-08-02%2faiscan.json',
                 '/2026-08-02/./aiscan.json',
                 '/2026-08-02/x/../aiscan.json'):
        assert req(_enc)[0] == 404, f'{_enc} served a retained scan file'
        assert req(_enc, headers=COOKIE)[0] == 404, _enc
    assert req('/2026-08-02/source.pdf')[0] == 200, \
        'and the files that are meant to be served still are'
    assert req('/2026-08-02/index.html')[0] == 200

    # The two POSTs served before anyone is authenticated cap their bodies
    # far below the upload limit. Without that, one request can park a thread
    # on the hash queue holding 40 MB of "password" plus everything parse_qs
    # copies out of it — the memory exhaustion that bounding the hashes was
    # supposed to close, arriving by another door.
    _big = urllib.parse.urlencode(
        {'email': 'boss@example.com', 'password': 'x' * 20000}).encode()
    status, body = req('/admin/login', method='POST', data=_big,
                       headers={'Content-Type': 'application/x-www-form-urlencoded'})
    assert status == 413 and b'8192' in body, (status, body[:200])
    status, body = req(f'/invite/{"a" * 43}', method='POST', data=_big,
                       headers={'Content-Type': 'application/x-www-form-urlencoded'})
    assert status == 413, 'redeeming a link is capped the same way'
    # The cap is auth-only: a PDF is still a PDF.
    status, body = req('/api/upload?sync=1', data=pdf,
                       headers={**COOKIE, 'Content-Type': 'application/pdf'})
    assert status == 200 and json.loads(body)['ok'], \
        'the upload limit is untouched by the auth cap'
    # And a normal-sized sign-in still goes through.
    assert login('boss@example.com', ADMIN_PW)[0] == 303

    # And end to end: a users.json damaged under the running app (the hand
    # edit this file invites, being untracked and edited on the box) answers
    # 503 everywhere it matters and is never written over — an operator who
    # saw a blank sign-in form instead would reasonably mint a new admin
    # straight over the accounts that are still in there.
    _users_json = os.path.join(scratch, 'users.json')
    _good = open(_users_json, 'rb').read()
    _damaged = b'{"users": {"boss@example.com": {"role": "admin"'
    with open(_users_json, 'wb') as fh:
        fh.write(_damaged)
    status, body = req('/admin', headers=COOKIE2)
    assert status == 503 and b'users.json' in body \
        and b'Nothing has been written over it' in body, (status, body[:200])
    status, body = req('/admin')
    assert status == 503, 'the sign-in page does not pretend to be a fresh install'
    status, body = req('/api/rerender-all', data=b'{}',
                       headers={**COOKIE2, 'Content-Type': 'application/json'})
    assert status == 503 and not json.loads(body)['ok'], (status, body)
    status, body = req('/admin/logout', method='POST', data=b'',
                       headers=COOKIE2)
    assert status == 503, 'even signing out refuses — it is a write'
    assert open(_users_json, 'rb').read() == _damaged, \
        'nothing was written over the damaged store'
    with open(_users_json, 'wb') as fh:
        fh.write(_good)
    assert req('/admin', headers=COOKIE2)[0] == 200, \
        'repairing the file signs everyone back in'

    # Every admin page's inline JS must actually parse.
    for js_path in ('/admin', '/admin/history', '/admin/users',
                    '/admin/edit/2026-08-02'):
        status, body = req(js_path, headers=COOKIE)
        assert status == 200, (js_path, status)
        check_page_js(body, js_path)

    out_dir = os.path.join(scratch, 'public', '2026-08-02')
    for f in ('index.html', 'guide.json', 'cover.jpg'):
        assert os.path.exists(os.path.join(out_dir, f)), f

    # The uploaded PDF is retained next to its output, and served.
    src = os.path.join(out_dir, 'source.pdf')
    assert os.path.exists(src) and open(src, 'rb').read() == pdf, 'source retained'
    status, body = req('/2026-08-02/source.pdf')
    assert status == 200 and body.startswith(b'%PDF-')

    # The newest Sunday is now the front page, and stays reachable by date.
    status, body = req('/')
    assert status == 200 and b'Love Unleashed' in body
    status, body = req('/2026-08-02/')
    assert status == 200 and b'Love Unleashed' in body
    assert b'class="weeknav"' in body and b'All Sundays' in body, 'week nav injected'
    status, body = req('/archive')
    assert status == 200 and b'/2026-08-02/' in body
    assert b'Love Unleashed' in body, 'archive shows sermon metadata'

    # A second published Sunday wires up prev/next both ways.
    shutil.copytree(os.path.join(scratch, 'public', '2026-08-02'),
                    os.path.join(scratch, 'public', '2026-08-09'))
    status, body = req('/2026-08-02/')
    assert b'href="/2026-08-09/"' in body and b'rel="next"' in body, 'next link'
    status, body = req('/')          # front page is now Aug 9
    assert b'href="/2026-08-02/"' in body and b'rel="prev"' in body, 'prev link'
    status, body = req('/2026-08-02')
    assert status == 301 or b'Love Unleashed' in body   # bare date redirects

    # Warnings persist and surface: uploads.log audit line, no review panel
    # while everything is clean, then badge + panel once a guide has warnings.
    log_path = os.path.join(scratch, 'uploads.log')
    assert os.path.exists(log_path)
    entries = [json.loads(l) for l in open(log_path)]
    assert any(e.get('ok') and e.get('dateISO') == '2026-08-02' for e in entries)
    assert any(not e.get('ok') for e in entries), 'failed attempts audited too'
    assert any(e.get('ok') and e.get('file') == 'WG_async.pdf' for e in entries), \
        'queued conversions audited like sync ones'
    assert any(e.get('action') == 'login' and not e.get('ok') for e in entries), \
        'failed sign-ins audited'
    status, body = req('/admin', headers=COOKIE)
    assert b'Needs review' not in body

    # Upload history: per-file batch results survive leaving the page —
    # browsable at /admin/history (gated), filterable by outcome, with the
    # original filename when the uploader sends X-Filename (the admin JS does,
    # percent-encoded).
    status, body = req('/api/upload?sync=1', data=pdf,
                       headers={**COOKIE, 'Content-Type': 'application/pdf',
                                'X-Filename': 'WG%202026%2008%2002.pdf'})
    assert status == 200 and json.loads(body)['ok'], (status, body)
    status, body = req('/admin/history')
    assert status == 401 and b'Sign in' in body, 'history gated like admin'
    status, body = req('/admin/history', headers=COOKIE)
    assert status == 200 and b'Upload History' in body
    assert 'no-store' in (LAST['headers'].get('Cache-Control') or '')
    assert b'&amp;nbsp;' not in body, 'timestamp nbsp must not be double-escaped'
    assert b'WG 2026 08 02.pdf' in body, 'filename recorded from X-Filename'
    assert b'/2026-08-02/' in body and '✔ published'.encode() in body
    assert '✖ failed'.encode() in body, 'failed conversions are in the history too'
    page = body.decode()
    assert page.index('WG 2026 08 02.pdf') < page.index('✖ failed'), 'newest first'
    status, body = req('/admin/history?status=failed', headers=COOKIE)
    assert status == 200 and '✖ failed'.encode() in body
    assert b'WG 2026 08 02.pdf' not in body, 'outcome filter hides published uploads'
    status, body = req('/admin/history?status=ok&limit=1', headers=COOKIE)
    assert status == 200 and b'show all' in body, 'limit paginates with a show-all link'
    status, body = req('/admin', headers=COOKIE)
    assert b'Recent uploads' in body and b'/admin/history' in body, \
        'admin page shows the recent-history card'

    # Failed conversions keep their PDF server-side; /api/retry re-enqueues
    # them without a re-upload, carrying any pinned date forward.
    status, body = req('/api/upload?date=2030-05-05', data=b'%PDF-garbage',
                       headers={**COOKIE, 'Content-Type': 'application/pdf',
                                'X-Filename': 'broken.pdf'})
    assert status == 200 and json.loads(body)['queued'], (status, body)
    gid = json.loads(body)['id']
    for _ in range(240):
        status, body = req('/api/status?ids=' + gid, headers=COOKIE)
        js = json.loads(body)['jobs'][gid]
        if js['status'] in ('ok', 'warned', 'failed'):
            break
        time.sleep(0.5)
    assert js['status'] == 'failed', js
    failed_dir = os.path.join(scratch, 'queue', 'failed')
    kept = [f for f in os.listdir(failed_dir) if not f.endswith('.meta')]
    assert len(kept) == 1 and kept[0].endswith('__broken.pdf'), kept
    assert os.path.exists(os.path.join(failed_dir, kept[0] + '.meta')), \
        'pinned date survives the failure'
    status, body = req('/admin', headers=COOKIE)
    assert b'Failed conversions' in body and b'broken.pdf' in body \
        and b'retryFailed' in body, 'failed card with retry UI'
    status, body = req('/api/retry', data=json.dumps({'name': 'nope.pdf'}).encode(),
                       headers={**COOKIE, 'Content-Type': 'application/json'})
    assert status == 404, 'unknown failed upload -> not found'
    status, body = req('/api/retry', data=json.dumps({'name': kept[0]}).encode(),
                       headers={**COOKIE, 'Content-Type': 'application/json'})
    assert status == 200 and json.loads(body)['ok'], body
    rid = json.loads(body)['id']
    for _ in range(240):
        status, body = req('/api/status?ids=' + rid, headers=COOKIE)
        js = json.loads(body)['jobs'][rid]
        if js['status'] in ('ok', 'warned', 'failed'):
            break
        time.sleep(0.5)
    assert js['status'] == 'failed', 'garbage still fails, via the retry path'
    kept2 = [f for f in os.listdir(failed_dir) if not f.endswith('.meta')]
    assert len(kept2) == 1 and kept2[0].endswith('__broken.pdf') and kept2 != kept, \
        'kept again under the new job id'
    entries = [json.loads(l) for l in open(log_path)]
    assert any(e.get('action') == 'retry' and e.get('dateOverride') == '2030-05-05'
               for e in entries), 'retry audited with the carried-over date'

    # Bulk re-convert runs through the server queue: jobs from stored
    # sources (unknown dates skipped), progress in the live snapshot, and
    # the stored source is never consumed.
    gj02 = os.path.join(scratch, 'public', '2026-08-02', 'guide.json')
    g02 = json.load(open(gj02))
    g02['warnings'] = ['synthetic warning for the batch test']
    json.dump(g02, open(gj02, 'w'))
    status, body = req('/api/reconvert-batch',
                       data=json.dumps({'dates': ['2026-08-02', '2026-08-02',
                                                  '1999-01-01']}).encode(),
                       headers={**COOKIE, 'Content-Type': 'application/json'})
    assert status == 200, (status, body)
    rb = json.loads(body)
    assert rb['ok'] and rb['queued'] == 1 and rb['skipped'] == ['1999-01-01'], rb
    assert rb['alreadyQueued'] == ['2026-08-02'], 'duplicate dates never stack'
    qs = None
    seen_batch = None
    for _ in range(240):
        status, body = req('/api/status?ids=', headers=COOKIE)
        qs = json.loads(body)['queue']
        if qs.get('batches'):
            seen_batch = qs['batches'][0]
        if not qs['waiting'] and not qs['converting']:
            break
        time.sleep(0.5)
    assert qs and not qs['waiting'] and not qs['converting'], qs
    assert seen_batch == {'total': 1, 'done': 0, 'failed': 0, 'cancelled': 0}, \
        (seen_batch, 'batch meter visible in the snapshot while in flight')
    assert qs['batches'] == [], 'settled batch pruned from the snapshot'
    g02 = json.load(open(gj02))
    assert g02['warnings'] == [], 'batch re-convert regenerated the guide'
    assert os.path.exists(os.path.join(scratch, 'public', '2026-08-02', 'source.pdf')), \
        'stored source survives re-conversion'
    entries = [json.loads(l) for l in open(log_path)]
    assert any(e.get('action') == 'reconvert-batch' and e.get('queued') == 1
               for e in entries), 'batch queueing audited'
    status, body = req('/api/reconvert-clear', data=b'{}',
                       headers={**COOKIE, 'Content-Type': 'application/json'})
    assert status == 200 and json.loads(body) == {'ok': True, 'cleared': 0}, \
        'clearing an idle queue is a no-op'

    gj = os.path.join(scratch, 'public', '2026-08-09', 'guide.json')
    g = json.load(open(gj))
    g['warnings'] = ['page 7: content without a label kept as an untitled item']
    json.dump(g, open(gj, 'w'))
    status, body = req('/archive')
    assert b'needs review' in body, 'archive badge for warned guide'
    status, body = req('/admin', headers=COOKIE)
    assert b'Needs review' in body and b'untitled item' in body, 'review panel lists warnings'
    assert b'Published Sundays' in body and b'adminAction' in body, 'management panel present'
    assert b'id="reconvertall"' in body and b'2026-08-09' in body, \
        'bulk re-convert offered for flagged Sundays with stored sources'
    assert b'id="reviewall"' in body, 'bulk mark-reviewed offered too'

    # Mark reviewed: warnings move to reviewedWarnings, panel and badge clear.
    def action(name, date, headers=None):
        return req(f'/api/{name}', data=json.dumps({'date': date}).encode(),
                   headers={**(COOKIE if headers is None else headers),
                            'Content-Type': 'application/json'})
    status, body = action('review', '2026-08-09', headers={})
    assert status == 401, 'no session, no action' 
    status, body = action('review', '2026-08-09')
    assert status == 200 and json.loads(body)['ok'], body
    g = json.load(open(gj))
    assert g['warnings'] == [] and 'untitled item' in g['reviewedWarnings'][0]
    status, body = req('/admin', headers=COOKIE)
    assert b'Needs review' not in body
    status, body = req('/archive')
    assert b'needs review' not in body

    # Re-convert rebuilds a Sunday from its stored source.pdf — server-side
    # parser passes without a re-upload — and lands in the history record.
    status, body = req('/admin', headers=COOKIE)
    assert b'Re-convert' in body, 'admin lists the re-convert action'
    assert b'id="reconverteverything"' in body, 'full-sweep re-convert offered'
    assert b'id="rerenderall"' in body, 'bulk re-render offered'
    assert b'adminAction(this,' in body and b'busyspin' in body, \
        'row buttons hand themselves to adminAction so the clicked one ' \
        'can show its running state'
    with open(os.path.join(out_dir, 'index.html'), 'w') as fh:
        fh.write('stale')
    status, body = action('reconvert', '2026-08-02')
    assert status == 200 and json.loads(body)['ok'], body
    assert b'Love Unleashed' in open(os.path.join(out_dir, 'index.html'), 'rb').read(), \
        're-convert regenerated the page from the stored PDF'
    entries = [json.loads(l) for l in open(log_path)]
    assert any(e.get('reconvert') and e.get('ok') for e in entries), \
        're-conversion audited as a conversion'
    status, body = req('/admin/history', headers=COOKIE)
    assert b'source.pdf' in body, 're-conversions appear in upload history'
    assert b' PT</td>' in body or b' PT<' in body, \
        'history times display with the Pacific label'
    assert entries[-1]['at'][-6:] in ('-07:00', '-08:00'), \
        'audit stamps are Pacific wall-clock with the offset recorded'
    os.remove(os.path.join(scratch, 'public', '2026-08-09', 'source.pdf'))
    status, body = action('reconvert', '2026-08-09')
    assert status == 404, 'no stored source -> not found, with guidance'

    # Merge re-convert: hand edits kept, everything unedited gains the
    # latest markup and accent colors from a fresh conversion of the PDF.
    status, body = req('/admin', headers=COOKIE)
    assert b'reconvert-merge' in body and b'id="refresheverything"' in body, \
        'admin offers the keep-edits re-convert, per Sunday and as a sweep'
    assert b'id="sweepstatus"' in body and b'qs.batches' in body, \
        'batch progress meter: sweep-card status line, fed by the server-side batches'
    mgj = os.path.join(out_dir, 'guide.json')
    g = json.load(open(mgj))
    # Simulate a pre-color, hand-edited Sunday: strip every accent, rewrite
    # one announcement by hand, and add one that never came from the PDF.
    for a in g['announcements']:
        a['color'] = None
        a['text'] = re.sub(r'</?span[^>]*>', '', a['text'])
    for ev in g['specialEvents']:
        ev['color'] = None
        ev['paragraphs'] = [re.sub(r'</?span[^>]*>', '', p) for p in ev['paragraphs']]
    g['announcements'][0]['text'] = 'Rewritten by hand — no longer the printed text.'
    g['announcements'].append({'heading': 'Hand Added', 'kind': 'note',
                               'text': 'Stays after the merge.', 'color': None})
    json.dump(g, open(mgj, 'w'))
    status, body = action('reconvert-merge', '2026-08-02')
    assert status == 200 and json.loads(body)['ok'], body
    merged = json.load(open(mgj))
    assert merged['announcements'][0]['text'] == \
        'Rewritten by hand — no longer the printed text.', 'hand edit kept'
    assert any(a.get('heading') == 'Hand Added' for a in merged['announcements']), \
        'operator-added announcement kept'
    by_head = {a.get('heading'): a for a in merged['announcements']}
    assert by_head['Coffee with Pastor']['color'] == '#632423', 'heading ink restored'
    assert '<span class="fc-' in by_head['August Communion Sunday']['text'] \
        or by_head['August Communion Sunday']['color'] == '#e36c0a', 'accents restored'
    assert merged['specialEvents'][0]['color'] == '#7030a0'
    assert '<span class="fc-7030a0">' in merged['specialEvents'][0]['paragraphs'][0], \
        'markup restored where the text was not edited'
    assert any('refreshed from the printed PDF (hand edits kept)' in n
               for n in merged['notes'])
    page = open(os.path.join(out_dir, 'index.html'), 'rb').read()
    assert b'Rewritten by hand' in page and b'fc-7030a0' in page, \
        'merge re-rendered with edits and colors together'
    entries = [json.loads(l) for l in open(log_path)]
    assert any(e.get('merge') and e.get('reconvert') and e.get('ok')
               for e in entries), 'merge audited as a merged re-conversion'

    # The batch endpoint carries the merge flag through the worker queue.
    g = json.load(open(mgj))
    g['specialEvents'][0]['color'] = None
    json.dump(g, open(mgj, 'w'))
    status, body = req('/api/reconvert-batch',
                       data=json.dumps({'dates': ['2026-08-02'], 'merge': True}).encode(),
                       headers={**COOKIE, 'Content-Type': 'application/json'})
    assert status == 200 and json.loads(body)['queued'] == 1, body
    marker = os.path.join(scratch, 'queue', 'reconvert', '2026-08-02')
    assert os.path.exists(marker), 'queued re-convert leaves its durable marker'
    for _ in range(240):
        status, body = req('/api/status?ids=', headers=COOKIE)
        qs = json.loads(body)['queue']
        if not qs['waiting'] and not qs['converting']:
            break
        time.sleep(0.5)
    merged = json.load(open(mgj))
    assert merged['specialEvents'][0]['color'] == '#7030a0', \
        'batch merge refreshed the accent'
    assert merged['announcements'][0]['text'] == \
        'Rewritten by hand — no longer the printed text.', \
        'batch merge kept the hand edit'
    assert not os.listdir(os.path.join(scratch, 'queue', 'reconvert')), \
        'settled jobs remove their durable markers'

    # Guide <-> original PDF navigation: the week-nav links to /DATE/original
    # when a source is stored; the viewer page links back and embeds the PDF.
    status, body = req('/2026-08-02/')
    assert status == 200 and b'/2026-08-02/original' in body, 'guide links its PDF'
    status, body = req('/2026-08-02/original')
    assert status == 200 and b'source.pdf' in body \
        and 'worship guide'.encode() in body, 'viewer embeds PDF and links back'
    status, body = req('/2026-08-09/')
    assert status == 200 and b'/2026-08-09/original' not in body, \
        'no stored source -> no link'
    status, body = req('/2026-08-09/original')
    assert status == 404, 'viewer 404s without a stored source'

    # Form editor: gated like the rest of admin; page loads with embedded
    # data; save sanitizes server-side, preserves protected fields, re-renders.
    status, body = req('/admin/edit/2026-08-09')
    assert status == 401 and b'Sign in' in body, 'editor gated too'
    status, body = req('/admin/edit/2026-08-09', headers=COOKIE)
    assert status == 200 and b'guide-data' in body and b'Love Unleashed' in body
    status, body = req('/admin/edit/1999-01-01', headers=COOKIE)
    assert status == 404

    g = json.load(open(gj))
    g['welcome']['body'][0]['text'] = 'Edited welcome <b>kept</b> <script>alert(1)</script>'
    g['series']['title'] = 'Edited <i>Title</i>'          # plain field: tags stripped
    g['dateISO'] = '1999-01-01'                            # protected: ignored
    g['warnings'] = ['forged']                             # protected: ignored
    g['bogusKey'] = {'x': 1}                               # unknown: dropped
    g['announcements'][1]['text'] = (
        'Accent <span class="fc-purple">kept</span> '
        '<span class="fc-7030a0">exact ink kept</span> '
        '<span class="fc-hack">rogue class</span> '
        '<span class="fc-12345g">rogue hex</span> '
        '<span onclick="x()" class="fc-gold">attributes</span>')
    g['announcements'][1]['color'] = 'purple'              # accent: whitelisted
    g['announcements'][2]['color'] = 'hotpink'             # off-palette: dropped
    status, body = req('/api/save',
                       data=json.dumps({'date': '2026-08-09', 'guide': g}).encode(),
                       headers={**COOKIE, 'Content-Type': 'application/json'})
    assert status == 200 and json.loads(body)['ok'], body
    saved = json.load(open(gj))
    assert '<b>kept</b>' in saved['welcome']['body'][0]['text']
    assert '<script>' not in saved['welcome']['body'][0]['text'], 'script neutralized'
    assert saved['series']['title'] == 'Edited Title', 'plain field stripped of tags'
    assert saved['dateISO'] == '2026-08-02', 'dateISO from file (fixture is a copy), forge ignored'
    assert saved['warnings'] == [], 'warnings come from the file, not the form'
    assert 'bogusKey' not in saved
    assert '<span class="fc-purple">kept</span>' in saved['announcements'][1]['text'], \
        'legacy palette span survives the sanitizer'
    assert '<span class="fc-7030a0">exact ink kept</span>' in saved['announcements'][1]['text'], \
        'exact-ink span survives the sanitizer'
    assert '<span class="fc-hack">' not in saved['announcements'][1]['text'] \
        and '<span class="fc-12345g">' not in saved['announcements'][1]['text'] \
        and '<span onclick' not in saved['announcements'][1]['text'], \
        'off-vocabulary spans neutralized'
    assert saved['announcements'][1]['color'] == 'purple'
    assert saved['announcements'][2]['color'] is None, 'off-palette accent dropped'
    g = json.load(open(gj))
    g['announcements'][1]['color'] = '#E36C0A'
    g['prayerRequests'][0]['nameColor'] = '#0070c0'
    status, body = req('/api/save',
                       data=json.dumps({'date': '2026-08-09', 'guide': g}).encode(),
                       headers={**COOKIE, 'Content-Type': 'application/json'})
    assert status == 200 and json.loads(body)['ok'], body
    saved = json.load(open(gj))
    assert saved['announcements'][1]['color'] == '#e36c0a', 'exact ink kept, lowercased'
    assert saved['prayerRequests'][0]['nameColor'] == '#0070c0', 'name accent kept'
    page = open(os.path.join(scratch, 'public', '2026-08-09', 'index.html')).read()
    assert 'Edited welcome <b>kept</b>' in page, 'save re-rendered the page'
    assert 'alert(1)' not in page or '<script>alert' not in page

    # Re-render rebuilds index.html from guide.json.
    idx = os.path.join(scratch, 'public', '2026-08-09', 'index.html')
    before = os.path.getmtime(idx)
    status, body = action('rerender', '2026-08-09')
    assert status == 200 and json.loads(body)['ok'], body
    assert os.path.getmtime(idx) >= before
    assert b'Love Unleashed' in open(idx, 'rb').read()

    # A re-render also shrinks a full-size PNG cover left by an older
    # publish: it becomes one bounded cover.jpg and the page inlines that.
    try:
        from PIL import Image
    except ImportError:
        Image = None
    if Image is not None:
        cdir = os.path.join(scratch, 'public', '2026-08-09')
        for f in os.listdir(cdir):
            if f.startswith('cover.'):
                os.unlink(os.path.join(cdir, f))
        Image.effect_noise((2400, 1800), 64).convert('RGB').save(os.path.join(cdir, 'cover.png'))
        status, body = action('rerender', '2026-08-09')
        assert status == 200 and json.loads(body)['ok'], body
        covers = sorted(f for f in os.listdir(cdir) if f.startswith('cover.'))
        assert covers == ['cover.jpg'], covers
        with Image.open(os.path.join(cdir, 'cover.jpg')) as j:
            assert max(j.size) == 1600, j.size
        # Published pages link to their images rather than inline them: the
        # files are served from the Sunday's own directory and the banner
        # from one shared URL, so a page carries no image data at all.
        page = open(idx, 'rb').read()
        assert b'src="/2026-08-09/cover.jpg"' in page, 'cover linked by absolute URL'
        assert b'src="/assets/banner.png"' in page, 'banner linked, not embedded'
        assert b'data:image/' not in page, 'no inlined image data left in the page'
        assert os.path.getsize(idx) < 200_000, os.path.getsize(idx)
        status, body = req('/2026-08-09/cover.jpg')
        assert status == 200 and body[:2] == b'\xff\xd8', 'the linked cover is served'
        assert LAST['headers'].get('Content-Type') == 'image/jpeg', LAST['headers'].get('Content-Type')
        status, body = req('/assets/banner.png')
        assert status == 200 and body[:8] == b'\x89PNG\r\n\x1a\n', 'the shared banner is served'
        assert LAST['headers'].get('Content-Type') == 'image/png'
        # The newest Sunday is also served at '/', where a relative image
        # URL would resolve against the wrong directory.
        status, body = req('/')
        assert status == 200 and b'data:image/' not in body
        for u in set(re.findall(rb'<img[^>]* src="([^"]+)"', body)):
            assert u.startswith(b'/'), u
            st, _ = req(u.decode())
            assert st == 200, (u, st)

        # Concurrent re-renders of a Sunday whose cover is still a PNG: every
        # one must render with the cover. Unserialized, the loser of the race
        # finds its PNG already replaced and writes a page with no cover.
        import threading
        for _ in range(3):
            os.unlink(os.path.join(cdir, 'cover.jpg'))
            Image.effect_noise((2400, 1800), 64).convert('RGB').save(os.path.join(cdir, 'cover.png'))
            results = []
            def _rr():
                st, bd = action('rerender', '2026-08-09')
                results.append(st == 200 and json.loads(bd)['ok'])
            threads = [threading.Thread(target=_rr) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert results == [True] * 6, results
            assert sorted(f for f in os.listdir(cdir) if f.startswith('cover.')) == ['cover.jpg']
            assert b'src="/2026-08-09/cover.jpg"' in open(idx, 'rb').read(), \
                'the page left by concurrent re-renders still has its cover'

    # Re-render all: one click rebuilds every published Sunday's page from
    # its stored guide.json with the current template — a template or
    # styling upgrade reaches the whole backlog without re-converting a
    # single PDF; hand-edits live in guide.json and are kept.
    status, body = req('/api/rerender-all', data=b'{}',
                       headers={'Content-Type': 'application/json'})
    assert status == 401, 'bulk re-render gated like every admin API'
    idx02 = os.path.join(scratch, 'public', '2026-08-02', 'index.html')
    for p in (idx, idx02):
        with open(p, 'w') as fh:
            fh.write('stale')
    status, body = req('/api/rerender-all', data=b'{}',
                       headers={**COOKIE, 'Content-Type': 'application/json'})
    assert status == 200, (status, body)
    ra = json.loads(body)
    assert ra['ok'] and ra['rendered'] >= 2 and 'failed' not in ra, ra
    assert b'Love Unleashed' in open(idx, 'rb').read() \
        and b'Love Unleashed' in open(idx02, 'rb').read(), \
        'every page rebuilt from its stored guide.json'
    entries = [json.loads(l) for l in open(log_path)]
    assert any(e.get('action') == 'rerender-all' and e.get('ok')
               and e.get('rendered') == ra['rendered'] for e in entries), \
        'bulk re-render audited'

    # Unpublish sets the folder aside (dot-prefixed, unserved) and the front
    # page falls back to the previous newest Sunday.
    status, body = action('unpublish', '2026-08-09')
    assert status == 200 and json.loads(body)['ok'], body
    aside = [f for f in os.listdir(os.path.join(scratch, 'public'))
             if f.startswith('.unpublished-2026-08-09')]
    assert aside, 'folder renamed aside, not deleted'
    status, body = req('/archive')
    assert b'/2026-08-09/' not in body
    status, body = req('/')
    assert b'2026-08-02' in body or b'August 2, 2026' in body
    status, body = req(f'/{aside[0]}/index.html')
    assert status == 404, 'unpublished folder is not served'
    # Including when the leading dot is spelled as an escape. The static
    # handler decodes before it resolves, so a deny that reads the request
    # line served withdrawn guides to anyone who asked for them this way.
    status, body = req('/%2e' + aside[0][1:] + '/index.html')
    assert status == 404, 'nor through a percent-encoded dot'
    status, body = req('/' + aside[0] + '/./index.html')
    assert status == 404
    status, body = action('unpublish', '2026-08-09')
    assert status == 404, 'acting on a gone date reports not found'

    # Sign out clears the cookie and the browser lands back on the login gate.
    # Signing out is a write, so a GET only offers the button. A
    # SameSite=Lax cookie rides along with any cross-site top-level
    # navigation, so a GET that destroyed the session would let any page —
    # or a link prefetcher — sign the office out.
    stale = dict(COOKIE)
    status, body = req('/admin/logout', headers=COOKIE)
    assert status == 200 and b'<form method="POST"' in body, (status, body[:160])
    assert req('/admin', headers=COOKIE)[0] == 200, 'the GET changed nothing'
    check_page_js(body, '/admin/logout')

    status, body = req('/admin/logout', method='POST', data=b'', headers=COOKIE)
    assert status == 303 and LAST['headers'].get('Location') == '/'
    assert 'Max-Age=0' in (LAST['headers'].get('Set-Cookie') or '')
    status, body = req('/admin', headers={'Cookie': 'wg_session='})
    assert status == 401, 'cleared cookie no longer signs in'

    # Signing out with a cookie that is not a session writes nothing: a
    # save is a whole-file write under the exclusive lock, and this path is
    # reachable without any credential at all.
    _users_json = os.path.join(scratch, 'users.json')
    _mtime = os.stat(_users_json).st_mtime_ns
    time.sleep(0.02)
    for _ in range(3):
        status, body = req('/admin/logout', method='POST', data=b'',
                           headers={'Cookie': 'wg_session=not-a-real-session'})
        assert status == 303, status
    assert os.stat(_users_json).st_mtime_ns == _mtime, \
        'an unknown session id rewrote the account store'
    status, body = req('/admin', headers=stale)
    assert status == 401, 'the signed-out session id is revoked, not just forgotten'
    assert req('/admin', headers=COOKIE2)[0] == 200, \
        'signing out one browser leaves the account\'s others alone'

    # Sermon search: title, scripture, and no-hit cases.
    status, body = req('/search?q=Unleashed')
    assert status == 200 and b'/2026-08-02/' in body and b'<mark>' in body
    status, body = req('/search?q=Matthew')
    assert status == 200 and b'/2026-08-02/' in body
    status, body = req('/search?q=zzzqqqxyzzy')
    assert status == 200 and b'No results' in body

    print('all app tests passed')
finally:
    proc.terminate()
    proc.wait(timeout=5)
    shutil.rmtree(scratch, ignore_errors=True)
