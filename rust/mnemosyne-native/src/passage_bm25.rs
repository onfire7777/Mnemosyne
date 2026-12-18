//! Rayon-parallel Rust `PassageIndex` (multi-granularity BM25 + binary sidecar).
//!
//! Matches `mnemosyne.passages.PassageIndex` scoring, stemming, subpassage
//! extraction (speaker rounds/turns, paragraphs, 3-sentence sliding windows, line blocks),
//! and incremental `add_text` semantics while running cold builds in parallel
//! across cores and persisting a compact binary sidecar (`MNPB`, see `SIDECAR_VERSION`) verified by
//! per-document `(session_id, blake2b-128)` digests on reload.

use std::collections::HashMap;
use std::io::Cursor;

use blake2::digest::consts::U16;
use blake2::{Blake2b, Digest};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyString};
use rayon::prelude::*;

use crate::tokenize::{for_each_sub_term, for_each_term};

type Blake2b128 = Blake2b<U16>;

const SIDECAR_MAGIC: &[u8; 4] = b"MNPB";
const SIDECAR_VERSION: u32 = 4;
/// Mirrors `passages._LINE_BLOCK_MAX_CHARS`; Python only uses a native build that exports it.
const LINE_BLOCK_MAX_CHARS: usize = 2000;

// ---------------------------------------------------------------------------
// Digest & Unicode-aware tokenizer (parity with mnemosyne.text._tokenize_pure)
// ---------------------------------------------------------------------------

#[inline]
fn digest_text(text: &str) -> [u8; 16] {
    Blake2b128::digest(text.as_bytes()).into()
}

#[inline]
fn is_cjk_char(c: char) -> bool {
    let cp = c as u32;
    matches!(
        cp,
        0x3040..=0x30FF
            | 0x3400..=0x4DBF
            | 0x4E00..=0x9FFF
            | 0xAC00..=0xD7AF
            | 0xF900..=0xFAFF
    )
}

#[inline]
fn is_word_char(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

#[inline]
fn is_cont_char(c: char) -> bool {
    (is_word_char(c) && !is_cjk_char(c)) || matches!(c, ':' | '+' | '.' | '/' | '-')
}

/// Token stream matching `mnemosyne.text.tokenize`:
/// - ASCII fast path delegates to `crate::tokenize::for_each_term`.
/// - Non-ASCII path mirrors `_UNICODE_TOKEN_RE` (expecting Latin accents to
///   already be casefolded/stripped by caller when needed).
fn for_each_term_any(text: &str, mut f: impl FnMut(&str)) {
    if text.is_ascii() {
        for_each_term(text, f);
        return;
    }
    let mut chars = text.char_indices().peekable();
    let mut buf = String::new();
    while let Some((start, ch)) = chars.next() {
        if !is_word_char(ch) {
            continue;
        }
        if is_cjk_char(ch) {
            buf.clear();
            for lc in ch.to_lowercase() {
                buf.push(lc);
            }
            if !buf.is_empty() {
                f(&buf);
            }
            continue;
        }
        let mut end = start + ch.len_utf8();
        while let Some(&(next_idx, next_ch)) = chars.peek() {
            if is_cont_char(next_ch) {
                end = next_idx + next_ch.len_utf8();
                chars.next();
            } else {
                break;
            }
        }
        let trimmed = text[start..end].trim_matches(|c| matches!(c, '.' | '/' | ':' | '+' | '-'));
        if trimmed.is_empty() {
            continue;
        }
        buf.clear();
        for c in trimmed.chars() {
            for lc in c.to_lowercase() {
                buf.push(lc);
            }
        }
        if buf.is_empty() {
            continue;
        }
        f(&buf);
        for_each_sub_term(&buf, &mut f);
    }
}

// ---------------------------------------------------------------------------
// Subpassage & user-line extraction — exact port of passages.py
// ---------------------------------------------------------------------------

fn space(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\x1c'..='\x1f')
}

// Match the Python speaker regex on the original spelling, before removing
// accents. Only ASCII, dotted/dotless i and long s can match these labels.
fn label_tail<'a>(s: &'a str, word: &str) -> Option<&'a str> {
    let mut chars = s.chars();
    for expected in word.chars() {
        let ch = match chars.next()? {
            'İ' | 'ı' => 'i',
            'ſ' => 's',
            c => c.to_ascii_lowercase(),
        };
        if ch != expected {
            return None;
        }
    }
    Some(chars.as_str())
}

fn match_speaker_prefix(line: &str) -> Option<(bool, &str)> {
    let s = line.trim_start_matches(space);
    let open = s.strip_prefix("**").or_else(|| s.strip_prefix(['*', '[']));
    let body = open.unwrap_or(s).trim_start_matches(space);
    for label in ["assistant", "system", "human", "agent", "user", "ai"] {
        let Some(tail) = label_tail(body, label) else {
            continue;
        };
        let user = matches!(label, "user" | "human")
            && body.as_bytes()[..label.len()].eq_ignore_ascii_case(label.as_bytes());
        let tail = tail.trim_start_matches(space);
        let content = if open.is_some() {
            let rest = tail
                .strip_prefix(':')
                .unwrap_or(tail)
                .trim_start_matches(space);
            let after = rest
                .strip_prefix("**")
                .or_else(|| rest.strip_prefix(['*', ']']))?
                .trim_start_matches(space);
            after.strip_prefix(':').unwrap_or(after)
        } else {
            tail.strip_prefix([':', '-'])?
        };
        return Some((user, content.trim_start_matches(space)));
    }
    None
}

fn line_break(c: char) -> bool {
    matches!(
        c,
        '\n' | '\r' | '\x0b' | '\x0c' | '\x1c'..='\x1e' | '\u{85}' | '\u{2028}' | '\u{2029}'
    )
}

/// Split non-dialogue text into paragraphs on blank lines (`\n\s*\n+`).
fn split_paragraphs(text: &str) -> Vec<&str> {
    let mut paragraphs: Vec<&str> = Vec::new();
    let mut start: Option<usize> = None;
    let mut end: usize = 0;
    let mut offset = 0usize;
    for raw_line in text.split_inclusive('\n') {
        let line_no_nl = raw_line.trim_end_matches(['\r', '\n']);
        if line_no_nl.trim_matches(space).is_empty() {
            if let Some(s) = start.take() {
                let para = text[s..end].trim_matches(space);
                if !para.is_empty() {
                    paragraphs.push(para);
                }
            }
        } else {
            if start.is_none() {
                start = Some(offset);
            }
            end = offset + line_no_nl.len();
        }
        offset += raw_line.len();
    }
    if let Some(s) = start {
        let para = text[s..end].trim_matches(space);
        if !para.is_empty() {
            paragraphs.push(para);
        }
    }
    paragraphs
}

/// Split prose into sentences on `(?<=[.!?])\s+`.
fn split_sentences(text: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let mut start = 0;
    for (i, _) in text.match_indices(['.', '!', '?']) {
        if text[i + 1..].starts_with(space) {
            out.push(text[start..=i].trim_matches(space));
            start = i + 1;
        }
    }
    let rest = text[start..].trim_matches(space);
    if !rest.is_empty() {
        out.push(rest);
    }
    out
}

/// Pack the stripped non-blank lines of `text` (split on `\n`) into blocks of at most
/// `LINE_BLOCK_MAX_CHARS` chars, counted from a block's first char to its last line's end.
fn split_line_blocks(text: &str) -> Vec<&str> {
    // (byte_start, byte_end, char_start)
    let mut blocks: Vec<(usize, usize, usize)> = Vec::new();
    let mut offset = 0usize;
    let mut char_offset = 0usize;
    for line in text.split('\n') {
        let rest = line.trim_start_matches(space);
        let trimmed = rest.trim_end_matches(space);
        if !trimmed.is_empty() {
            let lead = line.len() - rest.len();
            let start = offset + lead;
            let end = start + trimmed.len();
            let char_start = char_offset + line[..lead].chars().count();
            let char_end = char_start + trimmed.chars().count();
            match blocks.last_mut() {
                Some(block) if char_end - block.2 <= LINE_BLOCK_MAX_CHARS => block.1 = end,
                _ => blocks.push((start, end, char_start)),
            }
        }
        offset += line.len() + 1;
        char_offset += line.chars().count() + 1;
    }
    blocks.into_iter().map(|(s, e, _)| &text[s..e]).collect()
}

struct ExtractedSubpassages {
    rounds: Vec<String>,
    turns: Option<Vec<String>>,
    user: Option<String>,
}

fn extract_rounds_and_turns(raw: &str, text: &str) -> ExtractedSubpassages {
    if raw.contains([':', '-', ']', '*']) {
        let mut lines = Vec::new();
        let mut assistant = false;
        let mut dialogue: Vec<(bool, String)> = Vec::new();
        // Normalization preserves line boundaries. An extra blank between
        // CR and LF is whitespace for both the tokenizer and the tag parser.
        for (source, line) in raw.split(line_break).zip(text.split(line_break)) {
            let trimmed = source.trim_start_matches(space).as_bytes();
            if trimmed
                .get(..10)
                .is_some_and(|s| s.eq_ignore_ascii_case(b"assistant:"))
            {
                assistant = true;
            } else if trimmed
                .get(..5)
                .is_some_and(|s| s.eq_ignore_ascii_case(b"user:"))
            {
                assistant = false;
            }
            if !assistant {
                lines.push(line);
            }
            if let Some((user, original)) = match_speaker_prefix(source) {
                let content = if source == line {
                    original
                } else {
                    match_speaker_prefix(line).map_or(line, |(_, rest)| rest)
                };
                let label = if user { "User:" } else { "Assistant:" };
                dialogue.push((user, format!("{label} {content}")));
            } else if let Some((_, current)) = dialogue.last_mut() {
                current.push('\n');
                current.push_str(line);
            }
        }
        if !dialogue.is_empty() {
            let mut rounds = Vec::new();
            let mut turns = Vec::new();
            let mut iter = dialogue.into_iter().peekable();
            while let Some((is_user, mut part)) = iter.next() {
                if is_user {
                    turns.push(part.clone());
                    if let Some((_, reply)) = iter.next_if(|(u, _)| !*u) {
                        part.push('\n');
                        part.push_str(&reply);
                    }
                }
                rounds.push(part);
            }
            let content = lines.join("\n");
            let user =
                (!content.trim_matches(space).is_empty() && content != text).then_some(content);
            return ExtractedSubpassages {
                rounds,
                turns: Some(turns),
                user,
            };
        }
    }

    // Unlabelled prose has one segmentation for both scoring granularities.
    let paragraphs = if text.contains('\n') {
        split_paragraphs(text)
    } else {
        Vec::new()
    };
    let rounds = if paragraphs.len() > 1 {
        paragraphs.into_iter().map(str::to_owned).collect()
    } else {
        let sentences = split_sentences(text);
        if sentences.len() > 3 {
            (0..sentences.len())
                .step_by(2)
                .map(|i| sentences[i..(i + 3).min(sentences.len())].join(" "))
                .collect()
        } else {
            let blocks = if text.contains('\n') {
                split_line_blocks(text)
            } else {
                Vec::new()
            };
            if blocks.len() > 1 {
                blocks.into_iter().map(str::to_owned).collect()
            } else {
                vec![text.to_owned()]
            }
        }
    };
    ExtractedSubpassages {
        rounds,
        turns: None,
        user: None,
    }
}

// ---------------------------------------------------------------------------
// Per-doc counting & indexing (executed in parallel by Rayon)
// ---------------------------------------------------------------------------

// Most words are their own stem. Keep exact and stem counts in one
// table so each spelling is allocated and hashed once per passage.
const EXACT: usize = 0;
const STEM: usize = 1;
struct TermBag {
    counts: HashMap<Box<str>, [u32; 2]>,
    len: u32,
}

fn count_terms(text: &str) -> TermBag {
    let mut bag = TermBag {
        counts: HashMap::new(),
        len: 0,
    };
    for_each_term_any(text, |tok| {
        bag.len = bag.len.saturating_add(1);
        if let Some(counts) = bag.counts.get_mut(tok) {
            counts[EXACT] += 1;
        } else {
            bag.counts.insert(tok.into(), [1, 0]);
        }
    });
    bag
}

// Keep only rewritten values. Most alphabetic terms are their own stem.
type Stems = HashMap<Box<str>, Option<Box<str>>>;

struct DocIndexed {
    digest: [u8; 16],
    bags: Vec<TermBag>,
    user: usize,
    rounds: Vec<usize>,
    turns: Option<Vec<usize>>,
}

impl DocIndexed {
    fn collect_stems(&mut self, stems: &mut Stems, stem_fn: &Bound<'_, PyAny>) -> PyResult<()> {
        let mut rewrites = Vec::new();
        for bag in &mut self.bags {
            for (term, counts) in &mut bag.counts {
                let raw = term.as_ref();
                let replacement = if let Some(known) = stems.get(raw) {
                    known
                } else {
                    let value = stem_fn.call1((raw,))?;
                    let stem = value.cast::<PyString>()?.to_str()?;
                    stems
                        .entry(term.clone())
                        .or_insert_with(|| (raw != stem).then(|| stem.into()))
                };
                match replacement {
                    None => counts[STEM] = counts[EXACT],
                    Some(key) => rewrites.push((key.clone(), counts[EXACT])),
                }
            }
            for (stem, n) in rewrites.drain(..) {
                bag.counts.entry(stem).or_default()[STEM] += n;
            }
        }
        Ok(())
    }
}

fn index_one_doc(raw_text: &str, norm_text: &str) -> DocIndexed {
    // A session, user text, round and turn may be identical. Count that string
    // once, keeping each occurrence's own position for scoring and tie breaks.
    let parts = extract_rounds_and_turns(raw_text, norm_text);
    let mut bags = vec![count_terms(norm_text)];
    let mut seen = HashMap::new();
    let mut index = |s| {
        // Parsed role labels use canonical capitalization. Tokenization
        // folds ASCII case, so those labels need no second set of counts.
        if norm_text.eq_ignore_ascii_case(s) {
            return 0;
        }
        let s = parts
            .user
            .as_deref()
            .filter(|u| u.eq_ignore_ascii_case(s))
            .unwrap_or(s);
        *seen.entry(s).or_insert_with(|| {
            bags.push(count_terms(s));
            bags.len() - 1
        })
    };
    let user = parts.user.as_deref().map_or(0, &mut index);
    let rounds = parts
        .rounds
        .iter()
        .map(String::as_str)
        .map(&mut index)
        .collect();
    let turns = parts
        .turns
        .as_ref()
        .map(|v| v.iter().map(String::as_str).map(index).collect());
    DocIndexed {
        digest: digest_text(raw_text),
        bags,
        user,
        rounds,
        turns,
    }
}

// Most rare terms appear in a single source. Keep that posting inline and
// allocate a vector only when a second occurrence arrives.
enum Occurrences<T> {
    One(T),
    Many(Vec<T>),
}

impl<T> std::ops::Deref for Occurrences<T> {
    type Target = [T];
    fn deref(&self) -> &[T] {
        match self {
            Self::One(value) => std::slice::from_ref(value),
            Self::Many(list) => list,
        }
    }
}

type Postings<T> = HashMap<Box<str>, Occurrences<T>>;

fn export<T>(index: &Postings<T>) -> HashMap<&str, &[T]> {
    index
        .iter()
        .map(|(k, values)| (k.as_ref(), values.as_ref()))
        .collect()
}

fn post<T: Copy>(
    index: &mut Postings<T>,
    bag: &TermBag,
    field: usize,
    entry: impl Fn(u32) -> T,
    mut spellings: Option<&mut Spellings>,
) {
    use Occurrences::{Many, One};
    for (term, counts) in &bag.counts {
        let count = counts[field];
        if count == 0 {
            continue;
        }
        let item = entry(count);
        match index.get_mut(term) {
            Some(Many(list)) => list.push(item),
            Some(list) => *list = Many(vec![list[0], item]),
            None => {
                if let Some(words) = spellings.as_mut() {
                    add_spelling(words, term);
                }
                index.insert(term.clone(), One(item));
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Damerau-Levenshtein <= 1 for typo recovery directly over Rust vocabulary
// ---------------------------------------------------------------------------

// One packed string per initial and character count, scoped to the source index.
type Spellings = HashMap<(char, usize), String>;

fn add_spelling(words: &mut Spellings, word: &str) {
    if word.len() >= 6 && word.chars().all(char::is_alphabetic) {
        let n = word.chars().count();
        if n >= 6 {
            let list = words.entry((word.chars().next().unwrap(), n)).or_default();
            list.push_str(word);
            list.push('\0');
        }
    }
}

fn damerau_levenshtein_le_one(a: &str, b: &str) -> bool {
    let (mut a, mut b) = (a.chars(), b.chars());
    loop {
        let (left, right) = (a.as_str(), b.as_str());
        match (a.next(), b.next()) {
            (None, None) => return true,
            (x, y) if x == y => continue,
            // The first mismatch spends the only edit. Compare the remaining
            // UTF-8 slices after a substitution, deletion, insertion or swap.
            (x, y) => {
                return a.as_str() == b.as_str()
                    || a.as_str() == right
                    || b.as_str() == left
                    || (a.next() == y && b.next() == x && a.as_str() == b.as_str())
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Compact binary sidecar codec (`MNPB`, see `SIDECAR_VERSION`)
// ---------------------------------------------------------------------------

fn write_u32(buf: &mut Vec<u8>, v: u32) {
    buf.extend_from_slice(&v.to_le_bytes());
}

fn write_u64(buf: &mut Vec<u8>, v: u64) {
    buf.extend_from_slice(&v.to_le_bytes());
}

fn write_str(buf: &mut Vec<u8>, s: &str) {
    write_u32(buf, s.len() as u32);
    buf.extend_from_slice(s.as_bytes());
}

// Prose and dialogue lists each follow document order. Recombine only for
// compatibility exports and v4 sidecars, never for scoring.
fn ordered<T: Copy + Ord>(mut a: &[T], mut b: &[T], mut emit: impl FnMut(T)) {
    while let (Some((&x, xs)), Some((&y, ys))) = (a.split_first(), b.split_first()) {
        if x < y {
            emit(x);
            a = xs;
        } else {
            emit(y);
            b = ys;
        }
    }
    a.iter().chain(b).copied().for_each(emit);
}

fn lists<'a, T: 'a>(
    head: &'a Postings<T>,
    tail: &'a Postings<T>,
) -> impl Iterator<Item = (&'a str, &'a [T], &'a [T])> {
    head.iter()
        .map(|(k, v)| {
            (
                k.as_ref(),
                v.as_ref(),
                tail.get(k).map_or(&[][..], |v| v.as_ref()),
            )
        })
        .chain(
            tail.iter()
                .filter(|(k, _)| !head.contains_key(*k))
                .map(|(k, v)| (k.as_ref(), &[][..], v.as_ref())),
        )
}

fn export_parts<'a, T: Copy + Ord>(
    head: &'a Postings<T>,
    tail: &'a Postings<T>,
) -> HashMap<&'a str, Vec<T>> {
    lists(head, tail)
        .map(|(key, a, b)| {
            let mut values = Vec::with_capacity(a.len() + b.len());
            ordered(a, b, |entry| values.push(entry));
            (key, values)
        })
        .collect()
}

fn write_postings<const N: usize, T: Copy + Ord + Into<[u32; N]>>(
    buf: &mut Vec<u8>,
    head: &Postings<T>,
    tail: &Postings<T>,
) {
    let offset = buf.len();
    write_u32(buf, 0);
    let mut count = 0_u32;
    for (term, a, b) in lists(head, tail) {
        count += 1;
        write_str(buf, term);
        write_u32(buf, (a.len() + b.len()) as u32);
        ordered(a, b, |entry| {
            buf.extend_from_slice(entry.into().map(u32::to_le_bytes).as_flattened());
        });
    }
    buf[offset..offset + 4].copy_from_slice(&count.to_le_bytes());
}

fn read_bytes<'a>(cur: &mut Cursor<&'a [u8]>, n: usize) -> PyResult<&'a [u8]> {
    let pos = cur.position() as usize;
    let slice = *cur.get_ref();
    let end = pos
        .checked_add(n)
        .ok_or_else(|| PyValueError::new_err("sidecar read overflow"))?;
    if end > slice.len() {
        return Err(PyValueError::new_err("truncated passage sidecar"));
    }
    cur.set_position(end as u64);
    Ok(&slice[pos..end])
}

fn read_u32(cur: &mut Cursor<&[u8]>) -> PyResult<u32> {
    Ok(word(read_bytes(cur, 4)?))
}

fn read_u64(cur: &mut Cursor<&[u8]>) -> PyResult<u64> {
    let mut word = [0; 8];
    word.copy_from_slice(read_bytes(cur, 8)?);
    Ok(u64::from_le_bytes(word))
}

fn read_str(cur: &mut Cursor<&[u8]>) -> PyResult<String> {
    let len = read_u32(cur)? as usize;
    let b = read_bytes(cur, len)?;
    std::str::from_utf8(b)
        .map(|s| s.to_owned())
        .map_err(|_| PyValueError::new_err("invalid utf-8 in passage sidecar"))
}

// Check that even the smallest possible records fit before reserving space.
fn read_count(cur: &mut Cursor<&[u8]>, width: usize) -> PyResult<usize> {
    let n = read_u32(cur)? as usize;
    if n > (cur.get_ref().len() - cur.position() as usize) / width {
        return Err(PyValueError::new_err("truncated passage sidecar"));
    }
    Ok(n)
}

fn read_many<T>(n: usize, mut read: impl FnMut() -> PyResult<T>) -> PyResult<Vec<T>> {
    let mut items = Vec::with_capacity(n);
    for _ in 0..n {
        items.push(read()?);
    }
    Ok(items)
}

// A list has a fixed stride. Check the byte span once, then decode its records.
fn read_postings<T>(
    cur: &mut Cursor<&[u8]>,
    width: usize,
    mut spellings: Option<&mut Spellings>,
    read: impl Fn(&[u8]) -> PyResult<T>,
) -> PyResult<Postings<T>> {
    let count = read_count(cur, 8)?;
    let mut map = HashMap::with_capacity(count);
    for _ in 0..count {
        let term = read_str(cur)?;
        let n = read_count(cur, width)?;
        let bytes = read_bytes(cur, n * width)?;
        let list = if n == 1 {
            Occurrences::One(read(bytes)?)
        } else {
            Occurrences::Many(
                bytes
                    .chunks_exact(width)
                    .map(&read)
                    .collect::<PyResult<_>>()?,
            )
        };
        if let Some(words) = spellings.as_mut() {
            add_spelling(words, &term);
        }
        if map.insert(term.into_boxed_str(), list).is_some() {
            return Err(PyValueError::new_err("duplicate passage term"));
        }
    }
    Ok(map)
}

fn word(b: &[u8]) -> u32 {
    u32::from_le_bytes([b[0], b[1], b[2], b[3]])
}

fn read_index(b: &[u8], len: usize) -> PyResult<u32> {
    let i = word(b);
    if i as usize >= len {
        return Err(PyValueError::new_err("invalid passage index"));
    }
    Ok(i)
}

// ---------------------------------------------------------------------------
// PyClass: NativePassageIndex
// ---------------------------------------------------------------------------

fn idf(n: usize, df: usize) -> f64 {
    (1.0 + (n as f64 - df as f64 + 0.5) / (df as f64 + 0.5)).ln()
}

fn bm25(factor: f64, count: u32, length: u32, avg: f64) -> f64 {
    let c = count as f64;
    let norm = 1.2 * (0.25 + 0.75 * length as f64 / avg);
    factor * c * 2.2 / (c + norm)
}

type Weights = Vec<(String, f64)>;
type ScoreRow = (usize, f64, f64, f64, usize, f64, usize);

#[derive(Default)]
struct Scores {
    session: f64,
    best: [Option<(u32, f64)>; 2],
}

// A common term touches enough documents to pay for direct indexing. A rare
// term should not allocate or scan a corpus-sized array for two matches.
enum Matches {
    Dense(Vec<Option<Scores>>),
    Sparse(HashMap<usize, Scores>),
}

impl Matches {
    fn get(&mut self, i: usize) -> &mut Scores {
        match self {
            Self::Dense(rows) => rows[i].get_or_insert_default(),
            Self::Sparse(rows) => rows.entry(i).or_default(),
        }
    }
}

// Contiguous row lengths. A missing row has the same start as the next row.
#[derive(Default, PartialEq)]
struct Lengths {
    starts: Vec<usize>,
    values: Vec<u32>,
}

impl Lengths {
    fn row(&self, i: usize) -> &[u32] {
        let Some(&start) = self.starts.get(i) else {
            return &[];
        };
        let end = self.starts.get(i + 1).copied().unwrap_or(self.values.len());
        &self.values[start..end]
    }
}

#[derive(Default)]
struct Parts {
    lengths: Lengths,
    exact: Postings<(u32, u32, u32)>,
    stems: Postings<(u32, u32, u32)>,
    total: u64,
    count: u64,
}

impl Parts {
    fn read(cur: &mut Cursor<&[u8]>, lengths: Lengths, total: u64, count: u64) -> PyResult<Self> {
        let mut postings = || {
            read_postings(cur, 12, None, |c| {
                let doc = read_index(c, lengths.starts.len())?;
                let pos = read_index(&c[4..], lengths.row(doc as usize).len())?;
                Ok((doc, pos, word(&c[8..])))
            })
        };
        Ok(Self {
            exact: postings()?,
            stems: postings()?,
            lengths,
            total,
            count,
        })
    }

    fn append(&mut self, i: u32, bags: &[TermBag], parts: &[usize]) {
        self.count += parts.len() as u64;
        self.lengths
            .starts
            .resize(i as usize + 1, self.lengths.values.len());
        for (pos, &id) in parts.iter().enumerate() {
            let bag = &bags[id];
            let len = bag.len.max(1);
            self.total += u64::from(len);
            self.lengths.values.push(len);
            let entry = |c| (i, pos as u32, c);
            post(&mut self.exact, bag, EXACT, entry, None);
            post(&mut self.stems, bag, STEM, entry, None);
        }
    }
}

#[pyclass]
#[derive(Default)]
pub struct NativePassageIndex {
    spellings: Spellings,
    session_ids: Vec<String>,
    doc_digests: Vec<[u8; 16]>,
    lengths: Vec<u32>,
    user_lengths: Vec<u32>,
    // Each document has one row in common or matching rows in rounds and turns.
    common: Parts,
    rounds: Parts,
    turns: Parts,
    postings: Postings<(u32, u32)>,
    stem_postings: Postings<(u32, u32)>,
    user_stem_postings: Postings<(u32, u32)>,
    total_length: u64,
    total_user_length: u64,
    // Python stems per exact term; a cache, not persisted in the sidecar.
    stem_map: Stems,
}

fn average(total: u64, n: u64, empty: f64) -> f64 {
    if total == 0 {
        empty
    } else {
        total as f64 / n.max(1) as f64
    }
}

impl NativePassageIndex {
    fn matches_texts(&self, py: Python<'_>, texts: &[Bound<'_, PyString>]) -> PyResult<bool> {
        let views = texts
            .iter()
            .map(|s| s.to_str())
            .collect::<PyResult<Vec<_>>>()?;
        Ok(py.detach(|| {
            if views.len() < 32 {
                views
                    .iter()
                    .zip(&self.doc_digests)
                    .all(|(t, d)| digest_text(t) == *d)
            } else {
                views
                    .par_iter()
                    .zip(&self.doc_digests)
                    .all(|(t, d)| digest_text(t) == *d)
            }
        }))
    }

    fn part_lengths<'a>(&'a self, separate: &'a Parts) -> impl Iterator<Item = &'a [u32]> {
        (0..self.lengths.len()).map(move |i| match self.common.lengths.row(i) {
            [] => separate.lengths.row(i),
            row => row,
        })
    }

    fn append_doc_indexed(&mut self, session_id: String, doc: DocIndexed) -> (u32, u32) {
        let i = self.lengths.len() as u32;
        self.session_ids.push(session_id);
        self.doc_digests.push(doc.digest);
        let main = &doc.bags[0];
        let user = &doc.bags[doc.user];
        let user_len = user.len.max(1);
        self.lengths.push(main.len);
        self.user_lengths.push(user_len);
        self.total_length += main.len as u64;
        self.total_user_length += user_len as u64;
        post(
            &mut self.postings,
            main,
            EXACT,
            |c| (i, c),
            Some(&mut self.spellings),
        );
        post(&mut self.stem_postings, main, STEM, |c| (i, c), None);
        post(&mut self.user_stem_postings, user, STEM, |c| (i, c), None);
        let turns = doc.turns.as_ref().unwrap_or(&doc.rounds);
        if turns == &doc.rounds {
            self.common.append(i, &doc.bags, turns);
        } else {
            self.rounds.append(i, &doc.bags, &doc.rounds);
            self.turns.append(i, &doc.bags, turns);
        }
        (main.len, user_len)
    }

    fn score_sessions(
        &self,
        terms: &[(String, f64)],
        stems: &[(String, f64)],
        mut record: impl FnMut(usize, f64),
    ) {
        let mut add =
            |entries: Option<&Occurrences<(u32, u32)>>, weight: f64, lengths: &[u32], avg: f64| {
                if let Some(entries) = entries {
                    let factor = weight * idf(lengths.len(), entries.len());
                    for &(doc, count) in entries.iter() {
                        let i = doc as usize;
                        record(i, bm25(factor, count, lengths[i], avg));
                    }
                }
            };
        let avg = average(self.total_length, self.lengths.len() as u64, 1.0);
        let user_avg = average(self.total_user_length, self.user_lengths.len() as u64, 1.0);
        for (term, count) in terms {
            add(
                self.postings.get(term.as_str()),
                0.30 * count,
                &self.lengths,
                avg,
            );
        }
        for (stem, count) in stems {
            add(
                self.stem_postings.get(stem.as_str()),
                0.20 * count,
                &self.lengths,
                avg,
            );
            add(
                self.user_stem_postings.get(stem.as_str()),
                0.75 * count,
                &self.user_lengths,
                user_avg,
            );
        }
    }
}

#[pymethods]
impl NativePassageIndex {
    #[classattr]
    const LINE_BLOCK_MAX_CHARS: usize = LINE_BLOCK_MAX_CHARS;
    #[classattr]
    const SEGMENTATION_VERSION: u32 = 2;

    #[new]
    #[pyo3(signature = (raw_texts, norm_texts, session_ids, stem_fn))]
    pub fn new(
        py: Python<'_>,
        raw_texts: Vec<Bound<'_, PyString>>,
        norm_texts: Vec<Bound<'_, PyString>>,
        session_ids: Vec<String>,
        stem_fn: &Bound<'_, PyAny>,
    ) -> PyResult<Self> {
        if raw_texts.len() != norm_texts.len() || raw_texts.len() != session_ids.len() {
            return Err(PyValueError::new_err(
                "raw_texts, norm_texts, and session_ids must have identical lengths",
            ));
        }
        // Keep the Python strings alive while Rayon borrows their immutable bytes.
        // Limit intermediate counts to a batch, even on a large history.
        let pairs = raw_texts
            .iter()
            .zip(&norm_texts)
            .map(|(raw, norm)| Ok((raw.to_str()?, norm.to_str()?)))
            .collect::<PyResult<Vec<_>>>()?;
        let mut index = Self::default();
        let mut ids = session_ids.into_iter();
        for batch in pairs.chunks(128) {
            let mut docs: Vec<_> = py.detach(|| {
                if batch.len() >= 16 {
                    batch
                        .par_iter()
                        .map(|&(raw, norm)| index_one_doc(raw, norm))
                        .collect()
                } else {
                    batch
                        .iter()
                        .map(|&(raw, norm)| index_one_doc(raw, norm))
                        .collect()
                }
            });
            for doc in &mut docs {
                doc.collect_stems(&mut index.stem_map, stem_fn)?;
            }
            py.detach(|| {
                for (doc, id) in docs.into_iter().zip(&mut ids) {
                    index.append_doc_indexed(id, doc);
                }
            });
        }
        Ok(index)
    }

    pub fn add_text(
        &mut self,
        raw_text: &str,
        norm_text: &str,
        session_id: String,
        stem_fn: &Bound<'_, PyAny>,
    ) -> PyResult<(u32, u32)> {
        let mut doc = index_one_doc(raw_text, norm_text);
        doc.collect_stems(&mut self.stem_map, stem_fn)?;
        Ok(self.append_doc_indexed(session_id, doc))
    }

    pub fn len(&self) -> usize {
        self.lengths.len()
    }

    pub fn stats(&self) -> (u64, u64, u64, u64, u64, u64) {
        (
            self.total_length,
            self.total_user_length,
            self.common.total + self.rounds.total,
            self.common.count + self.rounds.count,
            self.common.total + self.turns.total,
            self.common.count + self.turns.count,
        )
    }

    pub fn lengths(&self) -> Vec<u32> {
        self.lengths.clone()
    }

    pub fn user_lengths(&self) -> Vec<u32> {
        self.user_lengths.clone()
    }

    pub fn round_lengths(&self) -> Vec<Vec<u32>> {
        self.part_lengths(&self.rounds)
            .map(<[u32]>::to_vec)
            .collect()
    }

    pub fn turn_lengths(&self) -> Vec<Vec<u32>> {
        self.part_lengths(&self.turns)
            .map(<[u32]>::to_vec)
            .collect()
    }

    pub fn has_term(&self, term: &str) -> bool {
        self.postings.contains_key(term)
    }

    pub fn has_stem(&self, stem: &str) -> bool {
        self.stem_postings.contains_key(stem)
    }

    /// Typo-recovery lookup over the Rust vocabulary without exporting postings to Python.
    pub fn typo_candidates(&self, term: &str) -> Vec<String> {
        let n = term.chars().count();
        if n < 6 || !term.chars().all(char::is_alphabetic) {
            return Vec::new();
        }
        let first = term.chars().next().unwrap();
        let mut matches: Vec<_> = (n - 1..=n + 1)
            .filter_map(|size| self.spellings.get(&(first, size)))
            .flat_map(|words| words.split_terminator('\0'))
            .filter(|word| damerau_levenshtein_le_one(term, word))
            .map(str::to_owned)
            .collect();
        matches.sort();
        matches
    }

    /// Parallel cryptographic digest verification that `(session_ids, texts)`
    /// matches this index 1-for-1 (replaces 40 MB Python string comparison).
    pub fn verify_passages(
        &self,
        py: Python<'_>,
        session_ids: Vec<String>,
        texts: Vec<Bound<'_, PyString>>,
    ) -> PyResult<bool> {
        if session_ids.len() != self.session_ids.len() || texts.len() != self.doc_digests.len() {
            return Ok(false);
        }
        if session_ids != self.session_ids {
            return Ok(false);
        }
        self.matches_texts(py, &texts)
    }

    /// Parallel check that `self` is an exact prefix of `(session_ids, texts)` for incremental append.
    pub fn verify_prefix(
        &self,
        py: Python<'_>,
        session_ids: Vec<String>,
        texts: Vec<Bound<'_, PyString>>,
    ) -> PyResult<bool> {
        let n = self.session_ids.len();
        if n == 0 || session_ids.len() <= n || texts.len() <= n {
            return Ok(false);
        }
        if session_ids[..n] != self.session_ids[..] {
            return Ok(false);
        }
        self.matches_texts(py, &texts[..n])
    }

    pub fn score_docs(
        &self,
        py: Python<'_>,
        expanded_counts: Vec<(String, f64)>,
        stem_expanded: Vec<(String, f64)>,
    ) -> HashMap<usize, f64> {
        py.detach(|| {
            let mut scores = HashMap::new();
            self.score_sessions(&expanded_counts, &stem_expanded, |i, score| {
                *scores.entry(i).or_default() += score;
            });
            scores
        })
    }

    /// Return `(doc_idx, fused_score, session_score, max_round_score, best_round_idx, max_turn_score, best_turn_idx)`
    /// for every document with non-zero score at session, round, or turn granularity.
    pub fn score_multi_granularity(
        &self,
        py: Python<'_>,
        expanded_counts: Vec<(String, f64)>,
        stem_expanded: Vec<(String, f64)>,
        alpha: f64,
        beta: f64,
    ) -> Vec<ScoreRow> {
        py.detach(|| {
            let n = self.lengths.len();
            let capacity = stem_expanded
                .iter()
                .filter_map(|(stem, _)| self.stem_postings.get(stem.as_str()).map(|v| v.len()))
                .max()
                .unwrap_or(0);
            let mut docs = if capacity > n / 3 {
                Matches::Dense((0..n).map(|_| None).collect())
            } else {
                Matches::Sparse(HashMap::with_capacity(capacity))
            };
            self.score_sessions(&expanded_counts, &stem_expanded, |i, score| {
                docs.get(i).session += score;
            });

            // Keep the first matching part inline. Only additional matches in the same
            // session need a separate accumulator, shared across the entire batch.
            let mut extra: HashMap<(u32, u32), f64> = HashMap::new();
            let shared = self.rounds.lengths.starts.is_empty();
            for (grain, tail) in [&self.rounds, &self.turns].into_iter().enumerate() {
                if shared && grain == 1 {
                    break;
                }
                let avg = average(
                    self.common.total + tail.total,
                    self.common.count + tail.count,
                    if grain == 0 { 60.0 } else { 25.0 },
                );
                for index in [&self.common, tail] {
                    if index.lengths.starts.is_empty() {
                        continue;
                    }
                    for (weight, query, corpus, parts) in [
                        (0.35, &expanded_counts, &self.postings, &index.exact),
                        (0.65, &stem_expanded, &self.stem_postings, &index.stems),
                    ] {
                        for (term, count) in query {
                            let Some(entries) = parts.get(term.as_str()) else {
                                continue;
                            };
                            let factor = weight
                                * count
                                * idf(
                                    n,
                                    corpus.get(term.as_str()).map_or(0, |entries| entries.len()),
                                );
                            for &(doc, pos, count) in entries.iter() {
                                let i = doc as usize;
                                let value = bm25(
                                    factor,
                                    count,
                                    index.lengths.values[index.lengths.starts[i] + pos as usize],
                                    avg,
                                );
                                let slot = &mut docs.get(i).best[grain];
                                let (first, score) = slot.get_or_insert((pos, 0.0));
                                if pos == *first {
                                    *score += value;
                                } else {
                                    *extra.entry((doc, pos)).or_default() += value;
                                }
                            }
                        }
                    }
                }
                for ((doc, pos), score) in extra.drain() {
                    let best = &mut docs.get(doc as usize).best[grain];
                    if let Some((i, value)) = *best {
                        if score > value || (score == value && pos < i) {
                            *best = Some((pos, score));
                        }
                    }
                }
            }
            let row = |(i, Scores { session, best })| {
                let (ri, r) = best[0].unwrap_or_default();
                let (ti, t) = best[usize::from(!shared)].unwrap_or_default();
                let fused = session + alpha * r + beta * t;
                (i, fused, session, r, ri as usize, t, ti as usize)
            };
            match docs {
                Matches::Dense(rows) => rows
                    .into_iter()
                    .enumerate()
                    .filter_map(|(i, s)| s.map(|v| row((i, v))))
                    .collect(),
                Matches::Sparse(rows) => {
                    let mut out: Vec<_> = rows.into_iter().map(row).collect();
                    out.sort_unstable_by_key(|r| r.0);
                    out
                }
            }
        })
    }

    /// One bit per topic stem. The Python caller uses source text for
    /// passages with added anchors and for queries with more than 64 stems.
    fn topic_masks(&self, py: Python<'_>, stems: Vec<String>) -> PyResult<Vec<u64>> {
        if stems.len() > 64 {
            return Err(PyValueError::new_err("a topic mask holds at most 64 stems"));
        }
        Ok(py.detach(|| {
            let mut masks = vec![0; self.lengths.len()];
            for (bit, stem) in stems.iter().enumerate() {
                if let Some(entries) = self.stem_postings.get(stem.as_str()) {
                    for &(i, _) in entries.iter() {
                        masks[i as usize] |= 1 << bit;
                    }
                }
            }
            masks
        }))
    }

    /// Process one timestamp at a time. A topic set contributes only its best
    /// original score, so equal dates and earlier boosts never feed back.
    #[staticmethod]
    fn topic_updates(py: Python<'_>, rows: Vec<(u64, f64, bool)>, current: bool) -> Vec<f64> {
        use std::cmp::Reverse;
        use std::collections::BTreeSet;

        py.detach(|| {
            let mut scores = Vec::with_capacity(rows.len());
            let mut best = HashMap::new();
            let mut leaders: BTreeSet<(Reverse<u64>, u64)> = BTreeSet::new();
            for group in rows.chunk_by(|_, next| !next.2) {
                for &(mask, raw, _) in group {
                    let mut score = raw;
                    if mask.count_ones() >= 2 {
                        for &(Reverse(bits), other) in &leaders {
                            let value = f64::from_bits(bits);
                            if value <= raw {
                                break;
                            }
                            if (current || mask.count_ones() >= other.count_ones())
                                && (mask & other).count_ones() >= 2
                            {
                                score = value;
                                break;
                            }
                        }
                    }
                    scores.push(score);
                }
                for &(mask, raw, _) in group {
                    if mask.count_ones() >= 2 && raw > 0.0 {
                        // Positive IEEE scores have the same ordering as their bits.
                        let bits = (raw * if current { 1.05 } else { 1.001 }).to_bits();
                        let old = best.entry(mask).or_insert(0);
                        if bits > *old {
                            leaders.remove(&(Reverse(*old), mask));
                            leaders.insert((Reverse(bits), mask));
                            *old = bits;
                        }
                    }
                }
            }
            scores
        })
    }

    /// Filter by matched content and requested granularity before any cutoff.
    /// Keep the complete score rows for the caller's citation receipts.
    fn score_candidates(
        &self,
        py: Python<'_>,
        weights: (Weights, Weights),
        blend: (f64, f64),
        content: Option<(Vec<String>, Vec<String>)>,
        limit: (usize, usize),
        ranking: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<Vec<ScoreRow>> {
        let (k, field) = limit;
        let n = self.lengths.len();
        let mut rows = self.score_multi_granularity(py, weights.0, weights.1, blend.0, blend.1);
        if rows.is_empty() {
            return Ok(rows);
        }
        py.detach(|| {
            let mask = content.map(|(terms, stems)| {
                let mut mask = vec![0u64; n.div_ceil(64)];
                for (index, words) in [
                    (&self.postings, &terms),
                    (&self.stem_postings, &stems),
                    (&self.user_stem_postings, &stems),
                ] {
                    for word in words {
                        if let Some(entries) = index.get(word.as_str()) {
                            for &(i, _) in entries.iter() {
                                mask[i as usize / 64] |= 1 << (i % 64);
                            }
                        }
                    }
                }
                mask
            });
            rows.retain(|row| {
                row.1 > 0.0
                    && match field {
                        3 => row.3 > 0.0,
                        5 => row.5 > 0.0,
                        _ => true,
                    }
                    && mask
                        .as_ref()
                        .is_none_or(|bits| bits[row.0 / 64] & (1 << (row.0 % 64)) != 0)
            });
        });
        // A small or sparse result costs less to send back than to prepare
        // corpus-wide keys. Queries needing later topic boosts have no ranking.
        let Some(rank) =
            ranking.filter(|_| rows.len() > 256 && rows.len() > n / 8 && k < rows.len() / 4)
        else {
            return Ok(rows);
        };
        let keys = rank.call0()?;
        let (order, factors): (&[u8], &[u8]) = keys.extract()?;
        if order.len() != n * 4 || !(factors.is_empty() || factors.len() == n * 8) {
            return Err(PyValueError::new_err("invalid passage ranking dimensions"));
        }
        py.detach(|| {
            let score = |row: &ScoreRow| {
                if factors.is_empty() {
                    row.1
                } else {
                    let at = row.0 * 8;
                    row.1 * f64::from_ne_bytes(factors[at..at + 8].try_into().unwrap())
                }
            };
            let tie = |i: usize| u32::from_ne_bytes(order[i * 4..i * 4 + 4].try_into().unwrap());
            rows.select_nth_unstable_by(k, |a, b| {
                score(b)
                    .total_cmp(&score(a))
                    .then_with(|| tie(a.0).cmp(&tie(b.0)))
            });
            rows.truncate(k);
        });
        Ok(rows)
    }

    // Lazy Python-compatibility exports (only invoked when callers explicitly read
    // `.postings` / `.round_postings` / `.turn_postings` attributes).
    pub fn export_postings(&self) -> HashMap<&str, &[(u32, u32)]> {
        export(&self.postings)
    }
    pub fn export_stem_postings(&self) -> HashMap<&str, &[(u32, u32)]> {
        export(&self.stem_postings)
    }
    pub fn export_user_stem_postings(&self) -> HashMap<&str, &[(u32, u32)]> {
        export(&self.user_stem_postings)
    }
    pub fn export_round_postings(&self) -> HashMap<&str, Vec<(u32, u32, u32)>> {
        export_parts(&self.common.exact, &self.rounds.exact)
    }
    pub fn export_round_stem_postings(&self) -> HashMap<&str, Vec<(u32, u32, u32)>> {
        export_parts(&self.common.stems, &self.rounds.stems)
    }
    pub fn export_turn_postings(&self) -> HashMap<&str, Vec<(u32, u32, u32)>> {
        export_parts(&self.common.exact, &self.turns.exact)
    }
    pub fn export_turn_stem_postings(&self) -> HashMap<&str, Vec<(u32, u32, u32)>> {
        export_parts(&self.common.stems, &self.turns.stems)
    }

    /// Serialize to compact binary sidecar bytes (`MNPB`, see `SIDECAR_VERSION`). Stores NO raw passage text.
    pub fn to_bytes<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        let bytes = py.detach(|| {
            // Reserve once for ordinary corpora. Cap estimates from serialized totals
            // by the number of checked rows, and tolerate an optimistic estimate.
            let mut buf = Vec::new();
            let estimate = self
                .total_length
                .saturating_mul(96)
                .min((self.lengths.len() as u64).saturating_mul(6144));
            let _ = buf.try_reserve_exact(usize::try_from(estimate).unwrap_or_default());
            buf.extend_from_slice(SIDECAR_MAGIC);
            write_u32(&mut buf, SIDECAR_VERSION);
            let n = self.lengths.len() as u32;
            write_u32(&mut buf, n);
            let totals: [u64; 6] = self.stats().into();
            for value in totals {
                write_u64(&mut buf, value);
            }
            for sid in &self.session_ids {
                write_str(&mut buf, sid);
            }
            for dig in &self.doc_digests {
                buf.extend_from_slice(dig);
            }
            for &l in self.lengths.iter().chain(&self.user_lengths) {
                write_u32(&mut buf, l);
            }
            let parts = [&self.rounds, &self.turns];
            for index in parts {
                for lengths in self.part_lengths(index) {
                    write_u32(&mut buf, lengths.len() as u32);
                    for &l in lengths {
                        write_u32(&mut buf, l);
                    }
                }
            }
            for index in [
                &self.postings,
                &self.stem_postings,
                &self.user_stem_postings,
            ] {
                write_postings::<2, _>(&mut buf, index, &HashMap::new());
            }
            let start = buf.len();
            for index in parts {
                write_postings::<3, _>(&mut buf, &self.common.exact, &index.exact);
                write_postings::<3, _>(&mut buf, &self.common.stems, &index.stems);
                // v4 stores both granularities, even for identical prose.
                if self.rounds.lengths.starts.is_empty() {
                    buf.extend_from_within(start..);
                    break;
                }
            }
            buf
        });
        PyBytes::new(py, &bytes)
    }

    /// Deserialize from `to_bytes()` payload (strictly bounds-checked).
    #[staticmethod]
    pub fn from_bytes(py: Python<'_>, payload: &[u8]) -> PyResult<Self> {
        py.detach(|| {
            let mut cur = Cursor::new(payload);
            let magic = read_bytes(&mut cur, 4)?;
            if magic != SIDECAR_MAGIC {
                return Err(PyValueError::new_err("invalid passage sidecar magic"));
            }
            let version = read_u32(&mut cur)?;
            if version != SIDECAR_VERSION {
                return Err(PyValueError::new_err(format!(
                    "unsupported passage sidecar version: {version}"
                )));
            }
            let n = read_count(&mut cur, 36)?;
            let total_length = read_u64(&mut cur)?;
            let total_user_length = read_u64(&mut cur)?;
            let total_round_length = read_u64(&mut cur)?;
            let total_rounds = read_u64(&mut cur)?;
            let total_turn_length = read_u64(&mut cur)?;
            let total_turns = read_u64(&mut cur)?;

            let session_ids = read_many(n, || read_str(&mut cur))?;
            let doc_digests = read_many(n, || {
                let mut d = [0u8; 16];
                d.copy_from_slice(read_bytes(&mut cur, 16)?);
                Ok(d)
            })?;
            let lengths = read_many(n, || read_u32(&mut cur))?;
            let user_lengths = read_many(n, || read_u32(&mut cur))?;
            let mut part_lengths = || -> PyResult<Lengths> {
                let mut lengths = Lengths::default();
                lengths.starts.reserve(n);
                for _ in 0..n {
                    lengths.starts.push(lengths.values.len());
                    let size = read_count(&mut cur, 4)? * 4;
                    lengths
                        .values
                        .extend(read_bytes(&mut cur, size)?.chunks_exact(4).map(word));
                }
                Ok(lengths)
            };
            let round_lengths = part_lengths()?;
            let turn_lengths = part_lengths()?;

            let mut docs = |words: Option<&mut Spellings>| {
                read_postings(&mut cur, 8, words, |c| {
                    Ok((read_index(c, n)?, word(&c[4..])))
                })
            };
            let mut spellings = Spellings::new();
            let postings = docs(Some(&mut spellings))?;
            let stem_postings = docs(None)?;
            let user_stem_postings = docs(None)?;
            let start = cur.position() as usize;
            let rounds = Parts::read(&mut cur, round_lengths, total_round_length, total_rounds)?;
            let end = cur.position() as usize;
            // Only skip decoding a turn index identical to the checked round
            // index, including totals, length bounds and every posting byte.
            let (common, rounds, turns) = if total_round_length == total_turn_length
                && total_rounds == total_turns
                && rounds.lengths == turn_lengths
                && payload[start..end] == payload[end..]
            {
                cur.set_position(payload.len() as u64);
                (rounds, Parts::default(), Parts::default())
            } else {
                let turns = Parts::read(&mut cur, turn_lengths, total_turn_length, total_turns)?;
                (Parts::default(), rounds, turns)
            };
            if (cur.position() as usize) != payload.len() {
                return Err(PyValueError::new_err("trailing bytes in passage sidecar"));
            }

            Ok(Self {
                spellings,
                session_ids,
                doc_digests,
                lengths,
                user_lengths,
                postings,
                stem_postings,
                user_stem_postings,
                total_length,
                total_user_length,
                common,
                turns,
                rounds,
                stem_map: HashMap::new(),
            })
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn spelling_edits_use_characters() {
        for (a, b, expected) in [
            ("", "", true),
            ("", "λ", true),
            ("AB", "", false),
            ("café", "caf", true),
            ("øabc", "aøbc", true),
            ("γάλα", "γάλβ", true),
            ("Γειά", "Γειά!", true),
            ("αβγδ", "γαβδ", false),
            ("αβγδ", "αγβδ", true),
            ("αβγ", "αδε", false),
        ] {
            assert_eq!(damerau_levenshtein_le_one(a, b), expected);
            assert_eq!(damerau_levenshtein_le_one(b, a), expected);
        }
    }

    #[test]
    fn speaker_prefix_matches_dialogue() {
        assert_eq!(
            match_speaker_prefix("User: Hello world"),
            Some((true, "Hello world"))
        );
        assert_eq!(
            match_speaker_prefix("**Assistant**: Reply"),
            Some((false, "Reply"))
        );
        assert_eq!(match_speaker_prefix("[Human]: Hi"), Some((true, "Hi")));
        assert_eq!(match_speaker_prefix("Plain prose line"), None);
    }

    #[test]
    fn line_blocks_pack_unpunctuated_logs() {
        let log: String = (0..120)
            .map(|i| {
                format!(
                    "  worker[{i}] GET /api/items/{i} status=200 latency={}ms",
                    i * 3
                )
            })
            .collect::<Vec<_>>()
            .join("\n");
        let blocks = split_line_blocks(&log);
        assert!(blocks.len() > 1);
        assert!(blocks
            .iter()
            .all(|b| b.chars().count() <= LINE_BLOCK_MAX_CHARS));
        let lines: Vec<&str> = log.lines().map(str::trim).collect();
        let rejoined: Vec<&str> = blocks
            .iter()
            .flat_map(|b| b.lines().map(str::trim))
            .collect();
        assert_eq!(rejoined, lines);
        assert_eq!(
            extract_rounds_and_turns(&log, &log).rounds.len(),
            blocks.len()
        );
        assert_eq!(split_line_blocks("short\nlog"), vec!["short\nlog"]);
    }

    #[test]
    fn speaker_case_does_not_recount_the_same_round_and_user_turn() {
        let text = "user: BLUE-Bird\nassistant: café";
        let doc = index_one_doc(text, text);
        assert_eq!(doc.rounds, [0]);
        assert_eq!(doc.turns, Some(vec![doc.user]));
        assert_eq!(doc.bags.len(), 2);
        let user = &doc.bags[doc.user].counts;
        assert_eq!(user["bird"][EXACT], 1);
        assert!(!user.contains_key("café"));
    }

    #[test]
    fn prose_between_dialogues_shares_storage_and_preserves_posting_order() {
        let mut index = NativePassageIndex::default();
        let dialogue = "User: cedar\nAssistant: cedar pine";
        for text in ["cedar", dialogue, "cedar cedar", dialogue, "cedar"] {
            index.append_doc_indexed(String::new(), index_one_doc(text, text));
        }
        assert_eq!(index.common.count, 3);
        assert_eq!(index.rounds.count, 2);
        assert_eq!(index.turns.count, 2);
        assert_eq!(
            index.export_round_postings()["cedar"],
            [(0, 0, 1), (1, 0, 2), (2, 0, 2), (3, 0, 2), (4, 0, 1)]
        );
        assert_eq!(
            index.export_turn_postings()["cedar"],
            [(0, 0, 1), (1, 0, 1), (2, 0, 2), (3, 0, 1), (4, 0, 1)]
        );
        assert!(!index.export_turn_postings().contains_key("pine"));
    }
}
