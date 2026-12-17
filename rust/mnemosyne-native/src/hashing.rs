//! Bit-identical port of `mnemosyne.text._hashing_embedding_pure`.
//!
//! blake2b digest_size=8 lives IN THE PARAMETER BLOCK (`Blake2b<U8>`),
//! NOT a truncation of the 64-byte digest — golden-verified against
//! `hashlib.blake2b(token, digest_size=8)`. Bucket = first 4 digest bytes
//! big-endian % dims; sign from digest[4] parity; accumulate in token order;
//! sequential sum-of-squares norm; norm == 0.0 returns the vector unnormalized.

use blake2::digest::consts::U8;
use blake2::{Blake2b, Digest};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyDict;

use crate::dense::neumaier_sum;
use crate::tokenize::for_each_term;

/// Keep occupied buckets in index order to preserve the dense sum and Python dict order.
fn weights(text: &str, dims: usize) -> PyResult<impl Iterator<Item = (usize, f64)>> {
    if dims == 0 {
        return Err(PyValueError::new_err(
            "embedding dimensions must be positive",
        ));
    }
    // NaN distinguishes an untouched slot from a bucket whose terms have cancelled.
    let mut counts = Vec::new();
    counts
        .try_reserve_exact(dims)
        .map_err(|_| PyValueError::new_err("invalid width"))?;
    counts.resize(dims, f64::NAN);
    let mut active = Vec::new();
    let hash = |word: &str| -> [u8; 8] { Blake2b::<U8>::digest(word.as_bytes()).into() };
    // Repeated short terms in longer documents dominate BLAKE2b calls.
    // A per-document table holds no text after this invocation returns.
    const SLOTS: usize = 512;
    let mut misses = 0;
    let mut cache = if text.len() >= 512 {
        vec![(0u128, [0; 8]); SLOTS]
    } else {
        Vec::new()
    };
    for_each_term(text, |token| {
        let digest = if !cache.is_empty() && token.len() <= 16 {
            // Terms contain no NUL. Compare the entire padded token on every hit.
            let mut k = [0u8; 16];
            k[..token.len()].copy_from_slice(token.as_bytes());
            let key = u128::from_le_bytes(k);
            let mixed = (key as u64) ^ ((key >> 64) as u64);
            // Multiplicative hashing only selects a slot. Collisions recompute.
            let slot = (mixed.wrapping_mul(0x9e37_79b9_7f4a_7c15) >> (64 - SLOTS.ilog2())) as usize;
            let entry = &mut cache[slot];
            if entry.0 == key {
                misses = 0;
                entry.1
            } else {
                let value = hash(token);
                *entry = (key, value);
                misses += 1;
                if misses == 64 {
                    cache.clear(); // Stop probing on streams of distinct identifiers.
                }
                value
            }
        } else {
            hash(token)
        };
        let index =
            u32::from_be_bytes([digest[0], digest[1], digest[2], digest[3]]) as usize % dims;
        let count = &mut counts[index];
        if count.is_nan() {
            active.push(index);
            *count = 0.0;
        }
        *count += if digest[4] & 1 == 0 { 1.0 } else { -1.0 };
    });
    active.sort_unstable();
    let norm = neumaier_sum(active.iter().map(|&i| counts[i] * counts[i])).sqrt();
    // All-zero inputs (including exact cancellation) emit no entries.
    Ok(active.into_iter().filter_map(move |i| {
        let value = counts[i];
        (value != 0.0).then(|| (i, value / norm))
    }))
}

#[pyfunction]
pub fn hashing_embedding(text: &str, dims: usize) -> PyResult<Vec<f64>> {
    let mut vec = Vec::new();
    vec.try_reserve_exact(dims)
        .map_err(|_| PyValueError::new_err("invalid width"))?;
    vec.resize(dims, 0.0);
    for (index, value) in weights(text, dims)? {
        vec[index] = value;
    }
    Ok(vec)
}

/// Transfer only occupied buckets to Python during sparse scans.
#[pyfunction]
pub fn hashing_nonzero<'py>(
    py: Python<'py>,
    text: &str,
    dims: usize,
) -> PyResult<Bound<'py, PyDict>> {
    let result = PyDict::new(py);
    for (index, value) in weights(text, dims)? {
        result.set_item(index, value)?;
    }
    Ok(result)
}

/// A projection-local inverted index. It retains normalized postings only,
/// never the documents or the strings supplied by a caller.
#[pyclass(frozen)]
pub struct NativeHashingIndex {
    columns: Vec<Vec<(usize, f64)>>,
    rows: usize,
}

#[pymethods]
impl NativeHashingIndex {
    #[new]
    fn new(inputs: &Bound<'_, PyAny>, dims: usize) -> PyResult<Self> {
        if dims == 0 {
            return Err(PyValueError::new_err(
                "embedding dimensions must be positive",
            ));
        }
        let mut columns = Vec::new();
        columns
            .try_reserve_exact(dims)
            .map_err(|_| PyValueError::new_err("invalid width"))?;
        columns.resize_with(dims, Vec::new);
        let mut rows = 0;
        for input in inputs.try_iter()? {
            let row = input?;
            if !row.is_none() {
                if let Ok(text) = row.extract::<&str>() {
                    if !text.is_ascii() {
                        return Err(PyValueError::new_err("Unicode rows require sparse weights"));
                    }
                    for (bucket, weight) in weights(text, dims)? {
                        columns[bucket].push((rows, weight));
                    }
                } else {
                    // Non-ASCII words follow the exact Python tokenizer and stem rules.
                    for (key, value) in row.cast::<PyDict>()?.iter() {
                        let column = columns
                            .get_mut(key.extract::<usize>()?)
                            .ok_or_else(|| PyValueError::new_err("bucket outside vector"))?;
                        column.push((rows, value.extract::<f64>()?));
                    }
                }
            }
            rows += 1;
        }
        Ok(Self { columns, rows })
    }

    /// Build a new view for an insertion, retaining the old one for active readers.
    /// Evidence precedes assertions, so their positions shift even on an append.
    fn inserted(&self, at: usize, inputs: &Bound<'_, PyAny>) -> PyResult<Self> {
        if at > self.rows {
            return Err(PyValueError::new_err("insertion outside projection"));
        }
        let extra = Self::new(inputs, self.columns.len())?;
        let mut columns = Vec::with_capacity(self.columns.len());
        for (old, new) in self.columns.iter().zip(extra.columns) {
            let (head, tail) = old.split_at(old.partition_point(|&(i, _)| i < at));
            let mut column = Vec::with_capacity(old.len() + new.len());
            column.extend_from_slice(head);
            column.extend(new.into_iter().map(|(i, w)| (i + at, w)));
            column.extend(tail.iter().map(|&(i, w)| (i + extra.rows, w)));
            columns.push(column);
        }
        Ok(Self {
            columns,
            rows: self.rows + extra.rows,
        })
    }

    fn top_k(&self, query: Vec<f64>, k: usize) -> PyResult<Vec<(usize, f64)>> {
        if query.len() != self.columns.len() {
            return Err(PyValueError::new_err("query width mismatch"));
        }
        let mut scores = vec![crate::dense::CompensatedSum::default(); self.rows];
        // Ascending bucket order reproduces the product stream of the scalar dot product.
        for (q, postings) in query.into_iter().zip(&self.columns) {
            if q != 0.0 {
                for &(row, weight) in postings {
                    scores[row].add(q * weight);
                }
            }
        }
        Ok(crate::positive_top_k(
            scores.into_iter().map(|score| score.total()),
            k,
        ))
    }
}
