#!/usr/bin/env python3
"""Pre-generated lesson narration for "Listen to this lesson".

Each lesson gets a spoken script written for the ear (src/audio-scripts/<slug>.txt,
Google Cloud Text-to-Speech "markup" with [pause short] / [pause long] tags). This
script turns those scripts into one normalised MP3 per lesson and keeps a manifest,
so re-running only regenerates lessons whose script (or voice settings) changed.

    python3 scripts/lesson_audio.py outline 003 017        # readable text of a lesson, to write a script from
    python3 scripts/lesson_audio.py check [003 ...]        # lint spoken scripts before sending them
    python3 scripts/lesson_audio.py build [003 ...] [--out DIR] [--force]
    python3 scripts/lesson_audio.py status                 # which lessons have audio, which are stale

The API key is read from the GOOGLE_TTS_KEY environment variable. It is sent only
to texttospeech.googleapis.com and never written to disk or printed.
"""
import base64
import datetime
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from bs4 import BeautifulSoup, Tag

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTENT = os.path.join(ROOT, 'Content')
SCRIPTS = os.path.join(ROOT, 'src', 'audio-scripts')
MANIFEST = os.path.join(ROOT, 'src', 'audio-manifest.json')
# What the site reads: where the MP3s are served from, and each lesson's length.
# Change AUDIO_BASE (e.g. to a CDN) if the files are hosted somewhere else.
AUDIO_INDEX = os.path.join(ROOT, 'audio-index.json')
AUDIO_BASE = 'https://github.com/vysakhsuresh/dotnetmadeeasy/releases/download/lesson-audio/'

ENDPOINT = 'https://texttospeech.googleapis.com/v1/text:synthesize'
VOICE = {'languageCode': 'en-US', 'name': 'en-US-Chirp3-HD-Sadaltager'}
AUDIO_CONFIG = {'audioEncoding': 'MP3', 'speakingRate': 0.95}
MAX_CHUNK_BYTES = 4500
BITRATE = '48k'
SAMPLE_RATE = 24000
LOUDNORM = 'I=-16:TP=-1.5:LRA=11'
GAP_BETWEEN_CHUNKS = 0.5    # seconds of silence where two API chunks are joined...
GAP_BEFORE_SECTION = 1.0    # ...or before a chunk that opens a new section ([pause long])
LEAD_IN, TAIL = 0.25, 0.8   # seconds of silence kept at the start and end of each file

# ---------------------------------------------------------------------------
# Pronunciation: applied to the spoken script only, never to the web page.
# Scripts are written with these spoken forms already; this is a safety net.
# Order matters: longer and more specific terms first.
# ---------------------------------------------------------------------------
PRONUNCIATION = [
    (r'ASP\.NET Core', 'A S P dot net Core'),
    (r'ASP\.NET', 'A S P dot net'),
    (r'\.NET Framework', 'dot net Framework'),
    (r'\.NET Core', 'dot net Core'),
    (r'\.NET', 'dot net'),
    (r'\bC#', 'C sharp'),
    (r'\bF#', 'F sharp'),
    (r'\bEF Core\b', 'E F Core'),
    (r'\bLINQ\b', 'link'),
    (r'\bNuGet\b', 'new get'),
    (r'\bProgram\.cs\b', 'Program dot C S'),
    (r'\.csproj\b', 'C S proj'),
    (r'\bConsole\.WriteLine\b', 'Console dot Write Line'),
    (r'\bConsole\.ReadLine\b', 'Console dot Read Line'),
    (r'\bJSON-RPC\b', 'J S O N R P C'),
    (r'\bAPIs\b', 'A P Is'),
    (r'\bAPI\b', 'A P I'),
    (r'\bSQL\b', 'sequel'),
    (r'\bJIT\b', 'jit'),
    (r'\bHTTPS\b', 'H T T P S'),
    (r'\bHTTP\b', 'H T T P'),
    (r'\b(SDK|CLI|IDE|CLR|GC|JWT|URL|IL|JVM|CPU|BCL|CTS|CLS|DTO|ORM|MVC|AOT|UI|VS|DI|IoC|TLS|GUID)s\b',
     lambda m: ' '.join(m.group(1)) + 's'),
    (r'\b(SDK|CLI|IDE|CLR|GC|JWT|URL|IL|JVM|CPU|BCL|CTS|CLS|DTO|ORM|MVC|AOT|UI|VS|DI|IoC|TLS)\b',
     lambda m: ' '.join(m.group(1))),
    (r'\bGUID\b', 'goo id'),
    (r'\bIEnumerable<T>', 'I Enumerable of T'),
    (r'\bIEnumerable\b', 'I Enumerable'),
    (r'\bIQueryable\b', 'I Queryable'),
    (r'\b([A-Z][A-Za-z]*)<([A-Za-z]+)>', r'\1 of \2'),       # List<int> -> List of int
    (r'\basync/await\b', 'async and await'),
    (r'\be\.g\.', 'for example'),
    (r'\bi\.e\.', 'that is'),
    (r'\betc\.', 'and so on'),
    (r'\.exe\b', ' dot E X E'),
    (r'\.dll\b', ' dot D L L'),
    (r'=>', 'arrow'),
]

# Things that must never reach the voice (symbols it would read or garble, and
# words the course style avoids). Checked after pronunciation is applied.
FORBIDDEN = [
    (r'[<>{};#`|\\]', 'code symbol'),
    (r'\.NET|C#', 'unconverted term'),
    (r'\.\.\.|…', 'ellipsis'),
    (r'\bsimply\b|\bobviously\b', 'banned word'),
    (r'\[(?!pause\]|pause short\]|pause long\])[^\]]*\]', 'unknown markup tag'),
    (r'\b\w+\.\w+\(', 'method call written as code'),
    (r'\bLesson \d+ of\b|\bPart \d+\b', 'number stuck in a phrase'),
]


def esc_check(text):
    """Return a list of (problem, excerpt) for anything the voice shouldn't read."""
    issues = []
    for pattern, label in FORBIDDEN:
        for m in re.finditer(pattern, text, flags=re.I if label == 'banned word' else 0):
            a, b = max(0, m.start() - 30), min(len(text), m.end() + 30)
            issues.append((label, text[a:b].replace('\n', ' ')))
    return issues


def speak_form(text):
    for pattern, repl in PRONUNCIATION:
        text = re.sub(pattern, repl, text)
    return text


# ---------------------------------------------------------------------------
# Lesson files
# ---------------------------------------------------------------------------
def lesson_files(selection=None):
    names = sorted(n for n in os.listdir(CONTENT) if re.match(r'\d{3}-.*\.html$', n))
    if selection:
        names = [n for n in names if n[:3] in selection or n[:-5] in selection]
    return names


def outline(path):
    """The lesson's readable text: headings, paragraphs, lists, tables and code
    placeholders, in page order. Used to write the spoken script and to notice
    when a lesson's text has changed since its audio was made."""
    soup = BeautifulSoup(open(path, encoding='utf-8').read(), 'lxml')
    main = soup.find('main')
    for sel in ['.standalone-lesson-header', 'style', 'script', '.quiz-question', '.standalone-related']:
        for el in main.select(sel):
            el.decompose()
    out = []

    def text_of(el):
        return re.sub(r'\s+', ' ', el.get_text(' ', strip=True)).strip()

    BLOCKS = ['p', 'ul', 'ol', 'table', 'h1', 'h2', 'h3', 'h4', 'div', 'pre', 'details', 'section', 'aside']

    def walk(el):
        for child in el.children:
            if not isinstance(child, Tag):
                continue
            classes = child.get('class') or []
            name = child.name
            if name in ('h1', 'h2', 'h3', 'h4'):
                out.append(f"\n{'#' * int(name[1])} {text_of(child)}")
            elif 'code-block' in classes or name == 'pre':
                code = child.get_text('\n').strip('\n')
                lines = code.splitlines()
                out.append('[CODE ' + str(len(lines)) + ' lines]\n' + '\n'.join('    ' + l for l in lines) + '\n[/CODE]')
            elif name == 'table':
                for tr in child.find_all('tr'):
                    out.append('| ' + ' | '.join(text_of(c) for c in tr.find_all(['th', 'td'])) + ' |')
            elif name in ('ul', 'ol'):
                for li in child.find_all('li', recursive=False):
                    nested = li.find(['ul', 'ol'])
                    if nested:
                        nested.extract()
                        out.append('- ' + text_of(li))
                        for sub in nested.find_all('li'):
                            out.append('    - ' + text_of(sub))
                    else:
                        out.append('- ' + text_of(li))
            elif name == 'p':
                t = text_of(child)
                if t:
                    out.append(t)
            elif 'step-label' in classes:
                out.append('STEP: ' + text_of(child))
            elif name in ('details', 'nav', 'svg', 'button'):
                continue
            elif child.find(BLOCKS) is None:
                t = text_of(child)        # a box or label holding plain text
                if t and t not in ('▼', '→'):
                    out.append(t)
            else:
                walk(child)

    walk(main)
    text = '\n'.join(out)
    return re.sub(r'\n{3,}', '\n\n', text).strip()


def page_sha(path):
    return hashlib.sha256(outline(path).encode('utf-8')).hexdigest()[:16]


def lesson_ids():
    course = json.load(open(os.path.join(ROOT, 'src', 'course.json'), encoding='utf-8'))
    return {l['href'].split('/')[-1][:-5]: (l['id'], l['title']) for b in course['books'] for p in b['parts'] for l in p['lessons']}


# ---------------------------------------------------------------------------
# Spoken scripts
# ---------------------------------------------------------------------------
def script_path(slug):
    return os.path.join(SCRIPTS, slug + '.txt')


def load_script(slug):
    raw = open(script_path(slug), encoding='utf-8').read()
    return speak_form(raw).strip()


def chunks_of(script):
    """Split at paragraph breaks (never inside a sentence when avoidable) into
    pieces under MAX_CHUNK_BYTES of UTF-8."""
    paras = [p.strip() for p in re.split(r'\n\s*\n', script) if p.strip()]
    pieces = []
    for p in paras:
        if len(p.encode('utf-8')) <= MAX_CHUNK_BYTES:
            pieces.append(p)
            continue
        buf = ''
        for s in re.split(r'(?<=[.!?]) +', p):
            if buf and len((buf + ' ' + s).encode('utf-8')) > MAX_CHUNK_BYTES:
                pieces.append(buf)
                buf = s
            else:
                buf = (buf + ' ' + s).strip()
        if buf:
            pieces.append(buf)
    chunks, buf = [], ''
    for p in pieces:
        cand = (buf + '\n\n' + p) if buf else p
        if len(cand.encode('utf-8')) > MAX_CHUNK_BYTES and buf:
            chunks.append(buf)
            buf = p
        else:
            buf = cand
    if buf:
        chunks.append(buf)
    return chunks


def script_sha(script):
    settings = json.dumps([VOICE, AUDIO_CONFIG, BITRATE, LOUDNORM], sort_keys=True)
    return hashlib.sha256((settings + '\n' + script).encode('utf-8')).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Synthesis
# ---------------------------------------------------------------------------
def synthesize(markup):
    key = os.environ.get('GOOGLE_TTS_KEY', '')
    url = ENDPOINT + ('?key=' + urllib.request.quote(key) if key else '')
    body = json.dumps({'input': {'markup': markup}, 'voice': VOICE, 'audioConfig': AUDIO_CONFIG}).encode('utf-8')
    delay = 2
    for attempt in range(6):
        req = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json; charset=utf-8'})
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                return base64.b64decode(json.load(r)['audioContent'])
        except urllib.error.HTTPError as e:
            detail = e.read().decode('utf-8', 'replace')[:3000]
            if e.code in (429, 500, 502, 503, 504) and attempt < 5:
                time.sleep(delay)
                delay *= 2
                continue
            raise SystemExit(f'Text-to-Speech request failed: HTTP {e.code}: {detail}')
        except urllib.error.URLError as e:
            if attempt < 5:
                time.sleep(delay)
                delay *= 2
                continue
            raise SystemExit(f'Text-to-Speech request failed: {e}')


def ff(*args):
    subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', *args], check=True)


def duration_of(path):
    out = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', path],
                         capture_output=True, text=True, check=True).stdout.strip()
    return float(out)


TRIM_ENDS = ('silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.05,'
             'areverse,silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.05,areverse')


def assemble(chunk_files, dest, title, chunk_texts=None):
    """Trim each API chunk's own leading and trailing silence, join them with a
    controlled gap, normalise loudness and encode one mono MP3 at speech quality."""
    with tempfile.TemporaryDirectory() as tmp:
        wavs = []
        gaps = {}
        for g in (GAP_BETWEEN_CHUNKS, GAP_BEFORE_SECTION):
            gaps[g] = os.path.join(tmp, f'gap{g}.wav')
            ff('-f', 'lavfi', '-i', f'anullsrc=r={SAMPLE_RATE}:cl=mono', '-t', str(g), gaps[g])
        for i, c in enumerate(chunk_files):
            w = os.path.join(tmp, f'c{i:03d}.wav')
            ff('-i', c, '-af', TRIM_ENDS, '-ac', '1', '-ar', str(SAMPLE_RATE), w)
            if wavs:
                opens_section = bool(chunk_texts) and chunk_texts[i].lstrip().startswith('[pause long]')
                wavs.append(gaps[GAP_BEFORE_SECTION if opens_section else GAP_BETWEEN_CHUNKS])
            wavs.append(w)
        lst = os.path.join(tmp, 'list.txt')
        open(lst, 'w').write(''.join(f"file '{w}'\n" for w in wavs))
        joined = os.path.join(tmp, 'joined.wav')
        ff('-f', 'concat', '-safe', '0', '-i', lst, '-c', 'copy', joined)
        trim = f'adelay={int(LEAD_IN * 1000)}:all=1,apad=pad_dur={TAIL}' 
        trimmed = os.path.join(tmp, 'trimmed.wav')
        ff('-i', joined, '-af', trim, '-ar', str(SAMPLE_RATE), trimmed)
        # Two-pass loudness normalisation so every lesson plays at the same level.
        meas = subprocess.run(['ffmpeg', '-hide_banner', '-i', trimmed, '-af', f'loudnorm={LOUDNORM}:print_format=json', '-f', 'null', '-'],
                              capture_output=True, text=True).stderr
        m = json.loads(meas[meas.rindex('{'):meas.rindex('}') + 1])
        ln = (f"loudnorm={LOUDNORM}:measured_I={m['input_i']}:measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}"
              f":measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true")
        ff('-i', trimmed, '-af', ln, '-ar', str(SAMPLE_RATE), '-ac', '1', '-c:a', 'libmp3lame', '-b:a', BITRATE,
           '-id3v2_version', '3', '-metadata', f'title={title}', '-metadata', 'artist=.NET Made Easy',
           '-metadata', 'album=.NET Made Easy: the C# and .NET course', dest)


def build(selection, out_dir, force):
    os.makedirs(out_dir, exist_ok=True)
    manifest = json.load(open(MANIFEST, encoding='utf-8')) if os.path.exists(MANIFEST) else {}
    ids = lesson_ids()
    totals = {'lessons': 0, 'chars': 0, 'bytes': 0, 'seconds': 0.0, 'skipped': 0}
    for name in lesson_files(selection):
        slug = name[:-5]
        if not os.path.exists(script_path(slug)):
            continue
        script = load_script(slug)
        problems = esc_check(script)
        if problems:
            raise SystemExit(f'{slug}: fix the spoken script first:\n' + '\n'.join(f'  {p}: ...{x}...' for p, x in problems[:20]))
        sha = script_sha(script)
        dest = os.path.join(out_dir, slug + '.mp3')
        if not force and manifest.get(slug, {}).get('script_sha') == sha and os.path.exists(dest):
            totals['skipped'] += 1
            continue
        chunks = chunks_of(script)
        chars = sum(len(c) for c in chunks)
        print(f'{slug}: {len(chunks)} requests, {chars:,} characters', flush=True)
        with tempfile.TemporaryDirectory() as tmp:
            files = []
            for i, c in enumerate(chunks):
                f = os.path.join(tmp, f'{i:03d}.mp3')
                open(f, 'wb').write(synthesize(c))
                files.append(f)
            assemble(files, dest, ids.get(slug, (None, slug))[1], chunks)
        secs, size = duration_of(dest), os.path.getsize(dest)
        entry = {
            'id': ids.get(slug, (None, None))[0],
            'file': os.path.relpath(dest, ROOT).replace(os.sep, '/') if dest.startswith(ROOT) else os.path.basename(dest),
            'seconds': round(secs, 1), 'bytes': size, 'chars': chars,
            'script_sha': sha, 'page_sha': page_sha(os.path.join(CONTENT, name)),
            'voice': VOICE['name'], 'rate': AUDIO_CONFIG['speakingRate'],
            'generated': datetime.date.today().isoformat(),
        }
        # Re-read under a lock so several builds can run side by side safely.
        with open(MANIFEST + '.lock', 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            manifest = json.load(open(MANIFEST, encoding='utf-8')) if os.path.exists(MANIFEST) else {}
            manifest[slug] = entry
            json.dump(dict(sorted(manifest.items())), open(MANIFEST, 'w', encoding='utf-8'), indent=1)
            write_index(manifest)
        totals['lessons'] += 1
        totals['chars'] += chars
        totals['bytes'] += size
        totals['seconds'] += secs
        print(f'  -> {os.path.relpath(dest, ROOT) if dest.startswith(ROOT) else dest}: {secs / 60:.1f} min, {size / 1e6:.2f} MB', flush=True)
    write_index(manifest)
    print(f"generated {totals['lessons']} lessons, skipped {totals['skipped']} unchanged; "
          f"{totals['chars']:,} characters, {totals['bytes'] / 1e6:.1f} MB, {totals['seconds'] / 3600:.2f} h of audio")


def write_index(manifest):
    """src/audio-index.all.json: every lesson that has narration, with its length.
    The live audio-index.json (what the players read) only changes with `publish`,
    so building more audio never points the site at files that aren't online yet."""
    index = {'base': AUDIO_BASE, 'lessons': {slug: m['seconds'] for slug, m in sorted(manifest.items())}}
    with open(os.path.join(ROOT, 'src', 'audio-index.all.json'), 'w', encoding='utf-8') as fh:
        fh.write(json.dumps(index, separators=(',', ':')) + '\n')


def publish(selection, base):
    """Write the live audio-index.json for the chosen lessons (or all), served from `base`."""
    manifest = json.load(open(MANIFEST, encoding='utf-8'))
    slugs = sorted(manifest) if selection == ['all'] else [f[:-5] for f in lesson_files(selection)]
    index = {'base': base, 'lessons': {s: manifest[s]['seconds'] for s in slugs if s in manifest}}
    with open(AUDIO_INDEX, 'w', encoding='utf-8') as fh:
        fh.write(json.dumps(index, separators=(',', ':')) + '\n')
    print(f'audio-index.json: {len(index["lessons"])} lessons from {base}')


def check(selection):
    bad = 0
    for name in lesson_files(selection):
        slug = name[:-5]
        if not os.path.exists(script_path(slug)):
            continue
        script = load_script(slug)
        issues = esc_check(script)
        n = len(chunks_of(script))
        words = len(re.sub(r'\[[^\]]*\]', ' ', script).split())
        print(f'{slug}: {words:,} words, ~{words / 140 / 0.95:.0f} min, {len(script):,} characters, {n} requests, '
              f'{"OK" if not issues else str(len(issues)) + " problems"}')
        for label, ex in issues[:25]:
            print(f'    {label}: ...{ex}...')
        bad += bool(issues)
    sys.exit(1 if bad else 0)


def status():
    manifest = json.load(open(MANIFEST, encoding='utf-8')) if os.path.exists(MANIFEST) else {}
    names = lesson_files()
    have_script = [n for n in names if os.path.exists(script_path(n[:-5]))]
    stale = [n for n in have_script if manifest.get(n[:-5], {}).get('script_sha') != script_sha(load_script(n[:-5]))]
    page_changed = [n for n in have_script if n[:-5] in manifest and manifest[n[:-5]]['page_sha'] != page_sha(os.path.join(CONTENT, n))]
    print(f'{len(names)} lessons; {len(have_script)} with spoken scripts; {len(manifest)} with audio')
    print(f'scripts changed since their audio was made: {len(stale)}', ' '.join(n[:3] for n in stale))
    print(f'lesson text changed since its audio was made (review the script): {len(page_changed)}', ' '.join(n[:3] for n in page_changed))


if __name__ == '__main__':
    args = sys.argv[1:]
    if not args:
        raise SystemExit(__doc__)
    cmd, rest = args[0], args[1:]
    sel = [a for a in rest if not a.startswith('--')]
    if cmd == 'outline':
        for n in lesson_files(sel):
            print(f'===== {n}\n{outline(os.path.join(CONTENT, n))}\n')
    elif cmd == 'check':
        check(sel)
    elif cmd == 'build':
        out = rest[rest.index('--out') + 1] if '--out' in rest else os.path.join(ROOT, 'audio')
        sel = [a for a in sel if a != out]
        build(sel, out, '--force' in rest)
    elif cmd == 'status':
        status()
    elif cmd == 'publish':
        base = rest[rest.index('--base') + 1] if '--base' in rest else AUDIO_BASE
        publish([a for a in sel if a != base], base)
    else:
        raise SystemExit(__doc__)
