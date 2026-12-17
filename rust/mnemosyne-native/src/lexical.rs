//! Bit-identical port of `mnemosyne.text.lexical_score` (parity note 2).
//!
//! The pure path iterates `Counter.items()` — Python dict insertion order,
//! i.e. FIRST-OCCURRENCE order of query tokens. Float accumulation order
//! depends on it, so `term_counts_ordered` preserves that order exactly.
//!
//! `ln` here is THE single documented transcendental exception to the kernel
//! float-op ban: it must match CPython `math.log` bit-for-bit (both call
//! platform libm log on aarch64-apple). Proven by the parity suite via the
//! tf=1..=10_000 loop over the test-only `_ln` helper plus the 200-example
//! hypothesis property on `lexical_score` itself.

use pyo3::prelude::*;
use rayon::prelude::*;

use crate::tokenize::for_each_term;

/// Query terms counted ONCE per call/scan: `terms` is first-occurrence-ordered
/// (term, count) pairs — Python `Counter.items()` insertion order — and
/// `index` maps each term to its position in `terms`.
struct QueryTerms {
    terms: Vec<(String, u64)>,
    index: std::collections::HashMap<String, usize>,
}

impl QueryTerms {
    fn new(query: &str) -> Self {
        let mut terms: Vec<(String, u64)> = Vec::new();
        let mut index: std::collections::HashMap<String, usize> = std::collections::HashMap::new();
        for_each_term(query, |tok| {
            if let Some(&i) = index.get(tok) {
                terms[i].1 += 1;
            } else {
                index.insert(tok.to_owned(), terms.len());
                terms.push((tok.to_owned(), 1));
            }
        });
        QueryTerms { terms, index }
    }
}

/// Score one text against pre-counted query terms. The pure path builds the
/// full doc Counter, but only two doc-side quantities ever reach the score:
/// each QUERY term's tf and the doc's TOTAL token count (`doc_len` = sum of
/// all counts). Accumulating exactly those (tf per query term in `tfs`, one
/// token counter) over the zero-alloc token visitor produces bit-identical
/// results: same integer tf/doc_len values, same float ops in the same
/// first-occurrence query order.
fn lexical_score_counted(q: &QueryTerms, tfs: &mut [u64], text: &str) -> f64 {
    if q.terms.is_empty() {
        return 0.0;
    }
    tfs.fill(0);
    let mut doc_len: u64 = 0;
    for_each_term(text, |tok| {
        doc_len += 1;
        if let Some(&i) = q.index.get(tok) {
            tfs[i] += 1;
        }
    });
    let doc_len = doc_len.max(1);
    let mut score = 0.0f64;
    for ((_, q_count), tf) in q.terms.iter().zip(tfs.iter()) {
        if *tf != 0 {
            score += (1.0 + (*tf as f64).ln()) * (*q_count as f64);
        }
    }
    score / (doc_len as f64).sqrt()
}

pub fn lexical_score_str(query: &str, text: &str) -> f64 {
    let q = QueryTerms::new(query);
    let mut tfs = vec![0u64; q.terms.len()];
    lexical_score_counted(&q, &mut tfs, text)
}

#[pyfunction]
pub fn lexical_score(query: &str, text: &str) -> f64 {
    lexical_score_str(query, text)
}

/// Rayon ACROSS texts only (per plan constraints); each per-text score is the
/// scalar-sequential `lexical_score_counted` over query term counts computed
/// ONCE and shared (the pure loop recomputes them per text, but they are
/// input-only — hoisting cannot change any per-text result). `map_init` gives
/// each rayon worker a reusable tf buffer; `collect` on the indexed parallel
/// iterator keeps results aligned to input order.
#[pyfunction]
pub fn lexical_scan(py: Python<'_>, query: &str, texts: Vec<String>) -> Vec<f64> {
    let q = QueryTerms::new(query);
    py.detach(|| {
        texts
            .par_iter()
            .map_init(
                || vec![0u64; q.terms.len()],
                |tfs, t| lexical_score_counted(&q, tfs, t),
            )
            .collect()
    })
}

/// TEST-ONLY: the exact `ln` used by `lexical_score`, exposed so the parity
/// suite can prove bit-equality with CPython `math.log` (the documented
/// transcendental exception). Not part of the kernel API surface.
#[pyfunction]
pub fn _ln(x: f64) -> f64 {
    x.ln()
}

/// Per-text postings shared across read scopes. A scope maps text IDs back to
/// visible positions, including repeated texts. Only those rows contribute to
/// document frequency, average length, or a score.
#[pyclass]
#[derive(Default)]
pub struct NativeBM25Index {
    postings: std::collections::HashMap<Box<str>, Postings>,
    lengths: Vec<u32>,
}

#[pyclass(frozen)]
struct LexicalView {
    first: Vec<usize>,
    next: Vec<usize>,
    norms: Vec<f64>,
}

impl LexicalView {
    fn positions(&self, text: u32) -> impl Iterator<Item = usize> + '_ {
        let start = self.first.get(text as usize).copied().unwrap_or(usize::MAX);
        std::iter::successors(Some(start), |&i| self.next.get(i).copied())
            .take_while(|&i| i != usize::MAX)
    }
}

// Identifiers often occur in just one document. Keep that posting inline
// until another document needs the same term.
enum Postings {
    One((u32, u32)),
    Many(Vec<(u32, u32)>),
}

impl NativeBM25Index {
    fn post(&mut self, key: &str, row: u32, count: u32) {
        let Some(column) = self.postings.get_mut(key) else {
            self.postings
                .insert(key.into(), Postings::One((row, count)));
            return;
        };
        match column {
            Postings::One(first) if first.0 == row => first.1 += count,
            Postings::One(first) => *column = Postings::Many(vec![*first, (row, count)]),
            Postings::Many(items) => {
                if let Some((_, prev)) = items.last_mut().filter(|(i, _)| *i == row) {
                    *prev += count;
                } else {
                    items.push((row, count));
                }
            }
        }
    }
}

#[pymethods]
impl NativeBM25Index {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    /// Build privately before publishing a shared index. Calling Python's
    /// stemmer can release the GIL, so readers must not see a partial index.
    #[staticmethod]
    fn from_ascii(texts: &Bound<'_, PyAny>, stem: &Bound<'_, PyAny>) -> PyResult<Self> {
        Self::from_projected(texts, stem)
    }

    /// Stream ASCII documents and Python-counted Unicode rows in original order.
    #[staticmethod]
    fn from_projected(texts: &Bound<'_, PyAny>, stem: &Bound<'_, PyAny>) -> PyResult<Self> {
        let mut index = Self::default();
        let mut vocabulary = std::collections::HashMap::<Box<str>, Box<str>>::new();
        for text in texts.try_iter()? {
            let text = text?;
            if text.is_instance_of::<pyo3::types::PyTuple>() {
                let (counts, length): (Bound<'_, pyo3::types::PyDict>, u32) = text.extract()?;
                index.append(&counts, length)?;
                continue;
            }
            let raw = text.extract::<&str>()?;
            if !raw.is_ascii() {
                return Err(pyo3::exceptions::PyValueError::new_err(
                    "expected ASCII text",
                ));
            }
            let row = u32::try_from(index.lengths.len())?;
            let mut length = 0u32;
            let mut record = |token: &str| -> PyResult<()> {
                length = length
                    .checked_add(1)
                    .ok_or_else(|| pyo3::exceptions::PyOverflowError::new_err("too many terms"))?;
                // ASCII tokens containing digits or punctuation are invariant
                // under text._bm25_stem. Their alphabetic sub-terms still stem.
                if !token.bytes().all(|b| b.is_ascii_alphabetic()) {
                    index.post(token, row, 1);
                } else if let Some(key) = vocabulary.get(token) {
                    index.post(key, row, 1);
                } else {
                    let key: String = stem.call1((token,))?.extract()?;
                    index.post(&key, row, 1);
                    vocabulary.insert(token.into(), key.into_boxed_str());
                }
                Ok(())
            };
            let mut result = Ok(());
            for_each_term(raw, |token| {
                if result.is_ok() {
                    result = record(token);
                }
            });
            result?;
            index.lengths.push(length);
        }
        Ok(index)
    }

    fn append(&mut self, counts: &Bound<'_, pyo3::types::PyDict>, length: u32) -> PyResult<u32> {
        let i = u32::try_from(self.lengths.len())?;
        // Commit an ID even on malformed extension inputs, so partial columns
        // cannot be mistaken for a later document.
        self.lengths.push(length);
        for (stem, count) in counts.iter() {
            self.post(stem.extract::<&str>()?, i, count.extract()?);
        }
        Ok(i)
    }

    fn project(&self, ids: Vec<usize>) -> PyResult<LexicalView> {
        let mut first = vec![usize::MAX; self.lengths.len()];
        let mut next = Vec::with_capacity(ids.len());
        let mut norms = Vec::with_capacity(ids.len());
        for id in ids {
            let length = self
                .lengths
                .get(id)
                .ok_or_else(|| pyo3::exceptions::PyValueError::new_err("unknown document"))?;
            next.push(std::mem::replace(&mut first[id], norms.len()));
            norms.push(f64::from(*length));
        }
        let total = norms.iter().sum::<f64>();
        let avg = if total > 0.0 {
            total / norms.len() as f64
        } else {
            1.0
        };
        for dl in &mut norms {
            *dl = 1.2 * (0.25 + 0.75 * (*dl / avg));
        }
        Ok(LexicalView { first, next, norms })
    }

    fn top_k(&self, view: &LexicalView, query: Vec<(String, u32)>, k: usize) -> Vec<(usize, f64)> {
        let n = view.norms.len();
        let mut scores = vec![0.0; n];
        for (stem, qtf) in query {
            if let Some(postings) = self.postings.get(stem.as_str()) {
                let column = match postings {
                    Postings::One(pair) => std::slice::from_ref(pair),
                    Postings::Many(column) => column.as_slice(),
                };
                let df = column
                    .iter()
                    .map(|&(doc, _)| view.positions(doc).count())
                    .sum::<usize>() as f64;
                let weight = (1.0 + (n as f64 - df + 0.5) / (df + 0.5)).ln() * f64::from(qtf);
                for &(doc, count) in column {
                    let tf = f64::from(count);
                    for i in view.positions(doc) {
                        scores[i] += weight * (tf * 2.2) / (tf + view.norms[i]);
                    }
                }
            }
        }
        crate::positive_top_k(scores.into_iter(), k)
    }
}
