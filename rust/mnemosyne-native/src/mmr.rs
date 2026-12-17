//! Bit-identical port of `algorithms.mmr_select` over pre-materialized
//! vectors (parity note 5), returning selection-order INDICES.
//!
//! Deliberately scalar sequential (no rayon): MMR is O(k·n) on at most
//! rerank-width items and determinism comes first. The objective keeps the
//! pure code's exact two-statement shape — no algebraic rearrangement:
//!
//! ```text
//! score = mmr_lambda * relevance - (1.0 - mmr_lambda) * diversity_penalty
//! score += base
//! ```
//!
//! Missing vector => relevance 0.0 AND no diversity penalty; the penalty's
//! max SKIPS None vectors of selected items (staying 0.0 when all of them
//! are None); strict `>` argmax => first-wins on input index; the selected
//! item is removed from `remaining`; loop until k or exhaustion. Normalized
//! mode uses supplied relevance and clips each cosine to the unit interval.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyFloat, PyList, PyTuple};

use crate::dense::cosine_seq;

/// `k` is `i64` (not `usize`) so non-positive values mirror the pure loop
/// guard `len(selected) < k` (=> empty selection), instead of failing
/// extraction on negative ints.
#[pyfunction]
pub fn mmr_select_indices(
    py: Python<'_>,
    base_scores: Vec<f64>,
    vectors: Vec<Option<Vec<f64>>>,
    query_vec: Vec<f64>,
    k: i64,
    mmr_lambda: f64,
) -> PyResult<Vec<usize>> {
    select(py, base_scores, vectors, Some(query_vec), k, mmr_lambda)
}

/// The caller retains text fallback for absent or mismatched embeddings.
#[pyfunction]
pub fn mmr_normalized_indices(
    py: Python<'_>,
    relevance: Vec<f64>,
    vectors: Vec<Vec<f64>>,
    k: i64,
    mmr_lambda: f64,
) -> PyResult<Vec<usize>> {
    select(
        py,
        relevance,
        vectors.into_iter().map(Some).collect(),
        None,
        k,
        mmr_lambda,
    )
}

/// Validate and copy built-in float rows together. Anything else must go
/// through Python's numeric checks and pairwise token fallback.
#[pyfunction]
pub fn mmr_plain_indices(
    py: Python<'_>,
    relevance: Vec<f64>,
    vectors: &Bound<'_, PyList>,
    k: i64,
    mmr_lambda: f64,
) -> PyResult<Option<Vec<usize>>> {
    fn finite<'py>(values: impl Iterator<Item = Bound<'py, PyAny>>) -> Option<Vec<f64>> {
        values
            .map(|v| {
                let x = v.cast_exact::<PyFloat>().ok()?.value();
                x.is_finite().then_some(x)
            })
            .collect()
    }

    let mut rows = Vec::with_capacity(vectors.len());
    let mut dims = None;
    for row in vectors.iter() {
        let values = if let Ok(v) = row.cast_exact::<PyTuple>() {
            finite(v.iter())
        } else if let Ok(v) = row.cast_exact::<PyList>() {
            finite(v.iter())
        } else {
            None
        };
        let Some(v) = values else { return Ok(None) };
        if v.is_empty() || v.len() != *dims.get_or_insert(v.len()) {
            return Ok(None);
        }
        rows.push(Some(v));
    }
    select(py, relevance, rows, None, k, mmr_lambda).map(Some)
}

fn select(
    py: Python<'_>,
    base_scores: Vec<f64>,
    vectors: Vec<Option<Vec<f64>>>,
    query_vec: Option<Vec<f64>>,
    k: i64,
    mmr_lambda: f64,
) -> PyResult<Vec<usize>> {
    if base_scores.len() != vectors.len() {
        return Err(PyValueError::new_err(format!(
            "mmr_select_indices: base_scores and vectors must be the same length \
             (got {} and {})",
            base_scores.len(),
            vectors.len()
        )));
    }
    Ok(py.detach(move || {
        let mut selected = Vec::new();
        let mut latest: Option<&[f64]> = None;
        // Compute each relevance once. Each remaining row needs only its
        // highest similarity so far and one dot product per new selection.
        let mut remaining: Vec<_> = vectors
            .iter()
            .enumerate()
            .map(|(i, v)| {
                let relevance = match &query_vec {
                    Some(query) => v.as_ref().map_or(0.0, |v| cosine_seq(query, v)),
                    None => base_scores[i],
                };
                (i, relevance, None::<f64>)
            })
            .collect();
        while !remaining.is_empty() && (selected.len() as i64) < k {
            let mut best = None;
            let mut best_score = f64::NEG_INFINITY;
            for (pos, &mut (i, relevance, ref mut penalty)) in remaining.iter_mut().enumerate() {
                if let (Some(v), Some(chosen)) = (vectors[i].as_deref(), latest) {
                    let mut similarity = cosine_seq(v, chosen);
                    if query_vec.is_none() {
                        // Python min(1.0, NaN) keeps 1.0 after overflow.
                        similarity = if similarity.is_nan() {
                            1.0
                        } else {
                            similarity.clamp(0.0, 1.0)
                        };
                    }
                    // Like Python max, preserve a negative or NaN first value
                    // and replace it only on strict improvement.
                    if penalty.is_none_or(|old| similarity > old) {
                        *penalty = Some(similarity);
                    }
                }
                let diversity_penalty = penalty.unwrap_or(0.0);
                let mut score = mmr_lambda * relevance - (1.0 - mmr_lambda) * diversity_penalty;
                if query_vec.is_some() {
                    score += base_scores[i];
                }
                if score > best_score {
                    best = Some(pos);
                    best_score = score;
                }
            }
            let Some(pos) = best else { break };
            let (i, _, _) = remaining.remove(pos);
            latest = vectors[i].as_deref();
            selected.push(i);
        }
        selected
    }))
}
