#!/usr/bin/env python3
"""Follow-along timings for the lesson narration.

For each lesson with an MP3, this works out when the narrator reaches each block
of the page (heading, paragraph, list item, code block, table...), so the players
can scroll the page and highlight what's being read.

    python3 scripts/lesson_sync.py 003 017        # or: all   (needs: pip install pocketsphinx)
    --audio DIR   where the MP3s are (default /home/claude/out/lesson-audio)

How it works
  1. Forced alignment (pocketsphinx) of the spoken script against the MP3 gives
     a start time for every spoken word, so every script sentence gets a time.
  2. The page is split into blocks (the same rule the browser uses, see
     assets/narration-sync.js). Each block is fingerprinted by its first words.
  3. A monotonic alignment matches script sentences to page blocks by shared
     words (rare words count more), so sentence order follows page order.
  4. audio-sync/<slug>.json = {"v":1,"marks":[[seconds, "fingerprint"], ...]}
"""
import json, math, os, re, subprocess, sys
from collections import Counter

from bs4 import BeautifulSoup, Tag

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'scripts'))
import lesson_audio as LA  # noqa: E402

OUT = os.path.join(ROOT, 'audio-sync')
BLOCK_TAGS = {'h2', 'h3', 'h4', 'p', 'li', 'pre', 'table', 'dt', 'dd', 'blockquote', 'figcaption'}
BLOCK_CLASSES = {'step-label'}
STOP = set("""a an the and or but if then so of to in on at for from by with as is are was were be been being it its
it's this that these those you you're your we we'll our they their there here's here what which who how why when where
can can't will won't would should could do does don't doesn't did not no yes just also very really let's let us one two
into out up down over about like than more most some any each all every other another same such only own too i me my
he she him her them s t ll re ve d m""".split())


# ── page blocks (keep in step with assets/narration-sync.js) ─────────────────
def fingerprint(text):
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', text.lower()).split())[:80]


def page_blocks(path):
    soup = BeautifulSoup(open(path, encoding='utf-8').read(), 'lxml')
    main = soup.find('main')
    for sel in ['.standalone-lesson-header', 'style', 'script', '.quiz-question', '.standalone-related',
                '.standalone-lesson-nav', '.ss-listen', 'nav']:
        for el in main.select(sel):
            el.decompose()

    def is_block(el):
        return el.name in BLOCK_TAGS or bool(BLOCK_CLASSES & set(el.get('class') or []))

    blocks = []
    for el in main.find_all(True):
        if not is_block(el):
            continue
        p, nested = el.parent, False
        while p is not None and p is not main:
            if isinstance(p, Tag) and is_block(p):
                nested = True
                break
            p = p.parent
        if nested:
            continue
        text = el.get_text()
        fp = fingerprint(text)
        if len(fp) < 3:
            continue
        blocks.append({'tag': el.name, 'fp': fp, 'text': text})
    return blocks


# ── words ────────────────────────────────────────────────────────────────────
def split_camel(t):
    return re.sub(r'(?<=[a-z0-9])(?=[A-Z])', ' ', t)


ORDINALS = {'first': '1', 'second': '2', 'third': '3', 'fourth': '4', 'fifth': '5', 'sixth': '6',
            'seventh': '7', 'eighth': '8', 'ninth': '9', 'tenth': '10', 'one': '1', 'two': '2', 'three': '3',
            'four': '4', 'five': '5', 'six': '6'}
SUFFIXES = ('ations', 'ation', 'ities', 'ity', 'ments', 'ment', 'ness', 'ings', 'ing', 'ies', 'ied',
            'ers', 'er', 'ed', 'ly', 'es', 'ty', 's')


def stem(w):
    if w in ORDINALS:
        return ORDINALS[w]
    for suf in SUFFIXES:
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            w = w[:-len(suf)]
            break
    return w[:7]


def content_words(text):
    t = LA.speak_form(split_camel(text))
    t = re.sub(r'[^A-Za-z0-9 ]+', ' ', t).lower()
    words = []
    for w in t.split():
        if w in STOP or (len(w) < 2 and not w.isdigit()):
            continue
        words.append(stem(w))
    return words


# ── forced alignment ─────────────────────────────────────────────────────────
def norm_words(text):
    t = re.sub(r'<[^>]+>', ' ', text)
    t = re.sub(r"[^A-Za-z' ]+", ' ', t).lower()
    return [w for w in t.split() if w]


def align(mp3, words):
    from pocketsphinx import Decoder, get_model_path
    pcm = subprocess.run(['ffmpeg', '-v', 'error', '-i', mp3, '-ac', '1', '-ar', '16000', '-f', 's16le', '-'],
                         capture_output=True, check=True).stdout
    mp = get_model_path()
    d = Decoder(hmm=os.path.join(mp, 'en-us', 'en-us'), dict=os.path.join(mp, 'en-us', 'cmudict-en-us.dict'),
                samprate=16000, loglevel='FATAL')
    for w in set(words):
        if d.lookup_word(w) is None:
            d.add_word(w, 'AH', True)
    d.set_align_text(' '.join(words))
    d.start_utt()
    d.process_raw(pcm, full_utt=True)
    d.end_utt()
    out = []
    segs = d.seg()
    if segs is None:      # no alignment found for this recording
        return out
    for seg in segs:
        w = re.sub(r'\(\d+\)$', '', seg.word)
        if w in ('<s>', '</s>', '<sil>', '[NOISE]'):
            continue
        out.append(seg.start_frame / 100.0)
    return out


def sentence_times(script, mp3, duration):
    """[(start_seconds, sentence_text)] for each spoken sentence."""
    spoken = LA.speak_form(script)
    pieces = [p.strip() for p in re.split(r'\[pause (?:short|long)\]|(?<=[.?!])\s+', spoken)]
    pieces = [p for p in pieces if norm_words(p)]
    counts = [len(norm_words(p)) for p in pieces]
    words = [w for p in pieces for w in norm_words(p)]
    starts = align(mp3, words)
    if len(starts) != len(words):  # alignment failed: fall back to evenly spread words
        print(f'  alignment gave {len(starts)} of {len(words)} words; using proportional timing')
        starts = [duration * i / max(1, len(words)) for i in range(len(words))]
    out, k = [], 0
    for p, c in zip(pieces, counts):
        out.append((starts[k], p))
        k += c
    return out


# ── sentence → block alignment ───────────────────────────────────────────────
def match(sentences, blocks):
    bw = [Counter(content_words(b['text'])) for b in blocks]
    df = Counter(w for c in bw for w in c)
    n = len(blocks)
    idf = {w: math.log(1 + n / df[w]) for w in df}
    bnorm = [math.sqrt(sum((idf[w]) ** 2 for w in c)) or 1 for c in bw]
    sw = [Counter(content_words(s)) for _, s in sentences]

    # every word (stop words too) for headings like "What is it?" that are all common words
    def raw(t):
        return set(stem(w) for w in re.sub(r'[^a-z0-9 ]+', ' ', LA.speak_form(split_camel(t)).lower()).split())
    braw = [raw(b['text']) if b['tag'] in ('h2', 'h3', 'h4') else None for b in blocks]
    sraw = [raw(s) for _, s in sentences]
    snorm2 = [sum(idf.get(w, 1.0) ** 2 for w in c) or 1 for c in sw]

    def sim(i, j):
        score = 0.0
        common = sw[i].keys() & bw[j].keys()
        if common:
            num = sum(idf[w] ** 2 for w in common)
            cosine = num / (math.sqrt(snorm2[i]) * bnorm[j])
            coverage = num / snorm2[i]          # how much of the sentence this block explains
            score = 0.5 * cosine + 0.5 * coverage
        if braw[j] and sraw[i]:
            jac = max(len(braw[j] & sraw[i]) / len(braw[j] | sraw[i]),
                      0.9 * len(braw[j] & sraw[i]) / len(braw[j]) if len(braw[j]) >= 3 else 0)
            if jac >= 0.6:
                score += 1.5 * jac               # the narrator is reading out this heading
        return score - 1e-4 * j                  # on a tie, move on as late as possible

    S, B, JUMP = len(sentences), len(blocks), 0.03
    NEG = -1e9
    # dp[j] = best score with current sentence assigned to block j
    prev = [sim(0, j) - JUMP * j for j in range(B)]
    back = []
    for i in range(1, S):
        run, arg = NEG, 0
        cur, bk = [0.0] * B, [0] * B
        for j in range(B):
            # run = max over j' <= j of prev[j'] - JUMP * (j - j')
            run -= JUMP
            if prev[j] >= run:
                run, arg = prev[j], j
            cur[j] = run + sim(i, j)
            bk[j] = arg
        back.append(bk)
        prev = cur
    j = max(range(B), key=lambda x: prev[x])
    assign = [0] * S
    assign[S - 1] = j
    for i in range(S - 1, 0, -1):
        j = back[i - 1][j]
        assign[i - 1] = j
    return assign


def build_sync(num, audio_dir):
    name = LA.lesson_files([num])[0]
    slug = name[:-5]
    mp3 = os.path.join(audio_dir, slug + '.mp3')
    sp = LA.script_path(slug)
    if not (os.path.exists(mp3) and os.path.exists(sp)):
        print(f'{slug}: no audio or script, skipped')
        return
    manifest = json.load(open(LA.MANIFEST, encoding='utf-8'))
    duration = manifest.get(slug, {}).get('seconds') or LA.duration_of(mp3)
    sents = sentence_times(open(sp, encoding='utf-8').read(), mp3, duration)
    blocks = page_blocks(os.path.join(LA.CONTENT, name))
    assign = match(sents, blocks)
    marks, last = [], -1
    for (t, _), j in zip(sents, assign):
        if j != last:
            marks.append([round(t, 2), blocks[j]['fp']])
            last = j
    os.makedirs(OUT, exist_ok=True)
    json.dump({'v': 1, 'marks': marks}, open(os.path.join(OUT, slug + '.json'), 'w', encoding='utf-8'),
              separators=(',', ':'))
    covered = len(set(assign))
    print(f'{slug}: {len(sents)} sentences -> {covered}/{len(blocks)} blocks, {len(marks)} marks')


if __name__ == '__main__':
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    audio_dir = '/home/claude/out/lesson-audio'
    if '--audio' in sys.argv:
        audio_dir = sys.argv[sys.argv.index('--audio') + 1]
        args = [a for a in args if a != audio_dir]
    if args == ['all']:
        args = [n[:3] for n in LA.lesson_files()]
    for n in args:
        build_sync(n, audio_dir)
