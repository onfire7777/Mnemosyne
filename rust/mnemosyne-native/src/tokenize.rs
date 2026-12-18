//! Bit-identical port of `mnemosyne.text.tokenize` for ASCII text (parity
//! note 3); `mnemosyne.text` routes non-ASCII text to its pure path.
//!
//! The pure pattern's character classes are ASCII-only, so Python's
//! `str.lower()` on a matched span equals `to_ascii_lowercase()`, and the
//! order is preserved exactly as in the pure path:
//! match -> lower -> strip("./:+-") -> drop empty. The matcher itself is a
//! hand-rolled maximal-ASCII-run scanner (see `for_each_token`) — for this
//! single-byte-class pattern it is exactly the regex's greedy leftmost
//! semantics, without per-match regex-engine overhead.

use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};
use std::collections::{HashMap, HashSet};

/// `[A-Za-z0-9_]` — the token-START class of the pure pattern.
#[inline]
fn is_start(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

/// `[A-Za-z0-9_:+./-]` — the token-CONTINUATION class of the pure pattern.
#[inline]
fn is_cont(b: u8) -> bool {
    is_start(b) || matches!(b, b':' | b'+' | b'.' | b'/' | b'-')
}

type ComparisonRow<'py> = (Bound<'py, PyList>, Bound<'py, PyList>, Bound<'py, PyList>);

/// Necessary conditions only. Python still checks every format and checksum.
#[pyfunction]
pub fn numeric_privacy_hints(text: &str) -> (bool, bool, bool) {
    let bytes = text.as_bytes();
    let (mut digits, mut dots, mut house) = (0usize, 0usize, false);
    let mut long = false;
    for (i, &b) in bytes.iter().enumerate() {
        match b {
            b'0'..=b'9' => {
                digits += 1;
                long |= digits >= 7;
                // A street number starts a word and ends at Python whitespace.
                if !house && (i == 0 || !is_start(bytes[i - 1])) {
                    let after = bytes[i..]
                        .iter()
                        .take(6)
                        .take_while(|c| c.is_ascii_digit())
                        .count();
                    house = matches!(bytes.get(i + after), Some(9..=13 | 28..=32));
                }
            }
            b'.' => {
                if i > 0
                    && bytes[i - 1].is_ascii_digit()
                    && bytes.get(i + 1).is_some_and(u8::is_ascii_digit)
                {
                    dots += 1;
                }
            }
            b' ' | b'-' => (),
            128..=255 => return (true, true, true),
            _ => digits = 0,
        }
    }
    (long, dots >= 3, house)
}

/// Select the Python substitutions that could change this ASCII passage.
/// Keep matching and formatting in Python, including exact decimal scaling.
#[pyfunction]
pub fn numeral_hints(text: &str, money: bool) -> Option<(bool, bool, bool, bool)> {
    let bytes = text.as_bytes();
    let (mut grouped, mut scale, mut decimal, mut clock) = (false, false, false, false);
    for (i, digit) in bytes.iter().enumerate() {
        if !digit.is_ascii_digit() {
            continue;
        }
        let tail = &bytes[i + 1..];
        match tail {
            [b',', b'0'..=b'9', ..] => grouped = true,
            // A scale suffix can expose a decimal ("2k.00") or a clock ("0.002k pm").
            [b'k' | b'K', ..] => {
                scale = true;
                decimal = money;
                clock = true;
            }
            [b'.', b'0'..=b'9', ..] if money => decimal = true,
            [b':', b'0'..=b'9', ..] => clock = true,
            _ if !clock => {
                // Python \s includes vertical tab and the ASCII information separators.
                let mut rest = tail;
                while let [9..=13 | 28..=32, more @ ..] = rest {
                    rest = more;
                }
                if let [b'a' | b'A' | b'p' | b'P', more @ ..] = rest {
                    clock = matches!(more, [b'm' | b'M', ..] | [b'.', b'm' | b'M', ..]);
                }
            }
            _ => {}
        }
    }
    (grouped || decimal || clock).then_some((grouped, scale, decimal, clock))
}

/// ASCII branch of _QUERY_WORD_RE. Retain the original spelling for name
/// checks, sharing the Python string when lowercasing would change nothing.
#[pyfunction]
pub fn action_words<'py>(
    py: Python<'py>,
    text: &str,
) -> PyResult<(Bound<'py, PyList>, Bound<'py, PyList>)> {
    let words = PyList::empty(py);
    let lower = PyList::empty(py);
    for token in text.split(|c: char| !c.is_ascii_alphanumeric() && !matches!(c, '\'' | '-')) {
        if token.is_empty() {
            continue;
        }
        let word = pyo3::types::PyString::new(py, token);
        words.append(&word)?;
        if token.bytes().any(|c| c.is_ascii_uppercase()) {
            lower.append(token.to_ascii_lowercase())?;
        } else {
            lower.append(word)?;
        }
    }
    Ok((words, lower))
}

/// Match [A-Za-z0-9]+(?:['-][A-Za-z0-9]+)*. Only ASCII bytes can start or
/// end a token, so every intervening gap is a complete UTF-8 slice.
#[pyfunction]
pub fn comparison_row<'py>(
    py: Python<'py>,
    text: &str,
    masked: bool,
) -> PyResult<ComparisonRow<'py>> {
    let bytes = text.as_bytes();
    let (words, gaps, caps) = (PyList::empty(py), PyList::empty(py), PyList::empty(py));
    let mut lower = String::new();
    // Reuse common words only within this passage. Keys borrow the input.
    let mut repeated = HashMap::<&str, Bound<'_, pyo3::types::PyString>>::new();
    let mut i = 0;
    let mut end = 0;
    while i < bytes.len() {
        if !bytes[i].is_ascii_alphanumeric() {
            i += 1;
            continue;
        }
        let start = i;
        i += 1;
        while i < bytes.len()
            && (bytes[i].is_ascii_alphanumeric()
                || (matches!(bytes[i], b'\'' | b'-')
                    && bytes.get(i + 1).is_some_and(u8::is_ascii_alphanumeric)))
        {
            i += 1;
        }
        let token = &text[start..i];
        // In the masked view only a lowercase possessive is stripped.
        let trim = token.ends_with("'s") || (!masked && token.ends_with("'S"));
        let word = if trim { &text[start..i - 2] } else { token };
        let cacheable = text.len() > 2048
            && word.len() > 1
            && word.as_bytes()[word.len() - 1].is_ascii_alphabetic();
        let cached = if cacheable { repeated.get(word) } else { None };
        if let Some(value) = cached {
            words.append(value)?;
        } else {
            lower.clear();
            lower.push_str(word);
            lower.make_ascii_lowercase();
            let value = pyo3::types::PyString::new(py, &lower);
            words.append(&value)?;
            if cacheable && repeated.len() < 128 {
                repeated.insert(word, value);
            }
        }
        caps.append(bytes[start].is_ascii_uppercase())?;
        gaps.append(if end == 0 { "" } else { &text[end..start] })?;
        end = i;
    }
    Ok((words, gaps, caps))
}

/// Project a long mixed-punctuation document only if every non-ASCII character
/// is a separator under the running Python interpreter's Unicode rules.
#[pyfunction]
pub fn project_separators(raw: &[u8], is_plain: &Bound<'_, PyAny>) -> PyResult<Option<String>> {
    let Ok(text) = std::str::from_utf8(raw) else {
        return Ok(None);
    };
    let mut projected = String::with_capacity(raw.len());
    let mut seen = Vec::new();
    for c in text.chars() {
        if c.is_ascii() {
            projected.push(c);
        } else {
            if !seen.contains(&c) {
                if seen.len() >= 32 || !is_plain.call1((c,))?.is_truthy()? {
                    return Ok(None);
                }
                seen.push(c);
            }
            projected.push(' ');
        }
    }
    Ok(Some(projected))
}

/// Extra words for grounding. Python provides both vocabularies. Scan
/// normalized text for number words and adjacent content words, but keep
/// identifier spelling and case from the unmodified source.
#[pyclass(frozen)]
pub struct SupportLexicon {
    numbers: HashMap<String, String>,
    stop: HashSet<String>,
}

#[pymethods]
impl SupportLexicon {
    #[new]
    fn new(numbers: HashMap<String, String>, stop: HashSet<String>) -> Self {
        Self { numbers, stop }
    }

    fn __call__<'py, 'a>(
        &self,
        py: Python<'py>,
        canon: &str,
        original: &'a str,
    ) -> PyResult<(Vec<String>, Bound<'py, PyDict>, Vec<&'a str>)> {
        let lower = canon.to_ascii_lowercase();
        let mut numbers = Vec::new();
        let compounds = PyDict::new(py);
        let mut joined = String::new();
        for phrase in lower.split(|c: char| !c.is_ascii_alphabetic() && c != ' ' && c != '\t') {
            let mut prev = None;
            for w in phrase.split_ascii_whitespace() {
                if let Some(value) = self.numbers.get(w) {
                    numbers.push(value.clone());
                }
                if w.len() < 3 || self.stop.contains(w) {
                    prev = None;
                } else if let Some(first) = prev.replace(w) {
                    joined.clear();
                    joined.push_str(first);
                    joined.push_str(w);
                    compounds.set_item(&joined, ())?;
                }
            }
        }
        let mut unique = HashSet::new();
        let ids = original
            .split(|c: char| !(c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '/' | ':')))
            .filter(|s| {
                let b = s.as_bytes();
                (b.windows(2)
                    .any(|p| p[0].is_ascii_lowercase() && p[1].is_ascii_uppercase())
                    || b.windows(3).any(|p| {
                        p[0].is_ascii_alphanumeric()
                            && !p[1].is_ascii_alphanumeric()
                            && p[2].is_ascii_alphanumeric()
                    }))
                    && unique.insert(*s)
            })
            .collect();
        Ok((numbers, compounds, ids))
    }
}

/// The grammar and vocabulary live in Python. Rule out only ASCII rows
/// containing neither a relevant whole word nor a possible numeric date.
#[pyclass(frozen)]
pub struct DateHints(HashSet<String>);

#[pymethods]
impl DateHints {
    #[new]
    fn new(words: Vec<String>) -> Self {
        Self(words.into_iter().collect())
    }

    fn __call__(&self, folded: &str) -> bool {
        let bytes = folded.as_bytes();
        let mut i = 0;
        while i < bytes.len() {
            let start = i;
            while i < bytes.len() && is_start(bytes[i]) {
                i += 1;
            }
            if i != start {
                let word = &folded[start..i];
                if self.0.contains(word)
                    || word.starts_with("quarter")
                    || matches!(word.as_bytes(), [b'q', b'1'..=b'4', ..])
                {
                    return true;
                }
                if bytes[i - 1].is_ascii_digit()
                    && matches!(bytes.get(i), Some(b'.' | b'-' | b'/'))
                    && bytes.get(i + 1).is_some_and(u8::is_ascii_digit)
                {
                    return true;
                }
            }
            i += 1;
        }
        false
    }
}

/// Zero-allocation token visitor: yields each token as a `&str` view into a
/// reusable lowercase buffer. Byte-identical to the pure
/// `re.findall(r"[A-Za-z0-9_][A-Za-z0-9_:+./-]*")` stream:
///
/// * both character classes are ASCII-only, so a maximal byte run starting at
///   an `is_start` byte and continuing over `is_cont` bytes is exactly one
///   greedy leftmost match (UTF-8 continuation bytes are >= 0x80 and never in
///   either class, so bytewise scanning cannot split a multi-byte char, and a
///   byte following an ASCII byte is always a char boundary);
/// * the trim set ('.', '/', ':', '+', '-') is untouched by ASCII lowercasing
///   and the span is all-ASCII, so trimming the raw span FIRST and lowercasing
///   the trimmed span equals `lower(match).strip("./:+-")`.
///
/// Proven by the tokenize parity tests (hypothesis over full unicode text +
/// goldens), which run `tokenize` (built on this visitor) against the
/// pure path.
pub fn for_each_token(text: &str, mut f: impl FnMut(&str)) {
    let bytes = text.as_bytes();
    let mut buf = String::new();
    let mut i = 0;
    while i < bytes.len() {
        if !is_start(bytes[i]) {
            i += 1;
            continue;
        }
        let start = i;
        i += 1;
        while i < bytes.len() && is_cont(bytes[i]) {
            i += 1;
        }
        let trimmed = text[start..i].trim_matches(|c| matches!(c, '.' | '/' | ':' | '+' | '-'));
        if trimmed.is_empty() {
            continue;
        }
        buf.clear();
        buf.push_str(trimmed);
        buf.make_ascii_lowercase();
        f(&buf);
    }
}

/// Emits the `_`-parts of an identifier with an ASCII letter, mirroring
/// `mnemosyne.text._underscore_parts`: each stripped of "./:+-", non-empty.
fn for_each_underscore_part(term: &str, f: &mut impl FnMut(&str)) {
    if !term.contains('_') || !term.bytes().any(|b| b.is_ascii_lowercase()) {
        return;
    }
    for part in term.split('_') {
        let cleaned = part.trim_matches(|c| matches!(c, '.' | '/' | ':' | '+' | '-'));
        if !cleaned.is_empty() {
            f(cleaned);
        }
    }
}

/// Emits the sub-terms of `token`, mirroring `mnemosyne.text._sub_terms`:
/// `-`-parts always, and `-`/`/`/`:`-parts when the token has '/' or ':' and an
/// ASCII letter (paths, URLs, host:port), each stripped of "./:+-", non-empty
/// and different from the token, in order, each followed by its own `_`-parts;
/// or the token's `_`-parts when it does not split.
pub(crate) fn for_each_sub_term(token: &str, mut f: impl FnMut(&str)) {
    let split_all = (token.contains('/') || token.contains(':'))
        && token.bytes().any(|b| b.is_ascii_lowercase());
    if !split_all && !token.contains('-') {
        for_each_underscore_part(token, &mut f);
        return;
    }
    for part in token.split(|c| c == '-' || (split_all && (c == '/' || c == ':'))) {
        let cleaned = part.trim_matches(|c| matches!(c, '.' | '/' | ':' | '+' | '-'));
        if !cleaned.is_empty() && cleaned != token {
            f(cleaned);
            for_each_underscore_part(cleaned, &mut f);
        }
    }
}

/// The full pure `_tokenize_pure` term stream: each token, then its sub-terms
/// (`for_each_sub_term`). Scoring, hashing, and text search use the same stream.
pub fn for_each_term(text: &str, mut f: impl FnMut(&str)) {
    for_each_token(text, |token| {
        f(token);
        for_each_sub_term(token, &mut f);
    });
}

#[pyfunction]
pub fn tokenize(text: &str) -> Vec<String> {
    let mut tokens = Vec::new();
    for_each_token(text, |token| tokens.push(token.to_owned()));
    tokens
}

#[pyfunction]
pub fn tokenize_terms(text: &str) -> Vec<String> {
    let mut terms = Vec::new();
    for_each_term(text, |term| terms.push(term.to_owned()));
    terms
}

/// Filter after compound expansion. Python supplies every possible initial,
/// including irregular spellings, and remains responsible for stemming.
#[pyfunction]
pub fn facet_terms(text: &str, initials: &[u8]) -> Vec<String> {
    let mut terms = Vec::new();
    for_each_term(text, |term| {
        if term.len() > 2 && initials.contains(&term.as_bytes()[0]) {
            terms.push(term.to_owned());
        }
    });
    terms
}

/// Group each spelling once, preserving the order before Python applies stemming.
#[pyfunction]
pub fn support_groups<'py>(
    py: Python<'py>,
    text: &str,
    extra: &str,
    noun_prevs: &Bound<'py, PyAny>,
) -> PyResult<[Bound<'py, PyDict>; 3]> {
    let groups = std::array::from_fn(|_| PyDict::new(py));
    let mut previous = pyo3::types::PyString::new(py, "");
    let mut joined = Vec::new();
    let hyphens = text.contains('-');
    let mut insert = |word: &str| -> PyResult<()> {
        let key = pyo3::types::PyString::new(py, word);
        // Emit joined spellings after all ordinary tokens, in first-seen order.
        if hyphens
            && word.contains('-')
            && !groups[2].contains(&key)?
            && word
                .split('-')
                .all(|p| !p.is_empty() && p.bytes().all(|b| b.is_ascii_alphabetic()))
        {
            joined.push(word.replace('-', ""));
        }
        if word == "wound" && noun_prevs.contains(&previous)? {
            groups[2].set_item("wound_noun", ())?;
        } else {
            groups[word.len().min(3) - 1].set_item(&key, ())?;
        }
        previous = key;
        Ok(())
    };
    for input in [text, extra] {
        let mut result = Ok(());
        for_each_term(input, |t| {
            if result.is_ok() {
                result = insert(t)
            }
        });
        result?;
    }
    for word in joined {
        groups[2].set_item(word, ())?;
    }
    Ok(groups)
}
