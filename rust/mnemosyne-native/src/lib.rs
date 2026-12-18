//! Byte-parity native kernels for Mnemosyne.
//!
//! PARITY CONTRACT (plan Global Constraints): every function is bit-identical
//! to its pure-Python counterpart. Scalar sequential f64 per item; rayon only
//! ACROSS items; no fused multiply-add, no transcendentals; allowed ops:
//! + - * / sqrt abs.

use pyo3::prelude::*;

mod dense;
mod hashing;
mod lexical;
mod mmr;
mod passage_bm25;
mod ppr;
mod quantized_dense;
mod tokenize;

#[pyfunction]
fn parity_marker() -> &'static str {
    "strict-ieee-scalar-v1"
}

/// Locate the top-level array without allocating strings for the events.
/// A miss leaves the entire record to the regular Python decoder.
#[pyfunction]
fn tool_events_range(py: Python<'_>, raw: &[u8]) -> Option<(usize, usize)> {
    use serde_json::value::RawValue;
    use std::collections::BTreeMap;

    py.detach(|| {
        let fields: BTreeMap<&str, &RawValue> = serde_json::from_slice(raw).ok()?;
        let events = fields.get("tool_events")?.get();
        if !events.starts_with('[') {
            return None;
        }
        let start = events.as_ptr() as usize - raw.as_ptr() as usize;
        Some((start, start + events.len()))
    })
}

/// Copy JSON-only result metadata without re-entering Python at each leaf.
/// Rich types, unsupported keys and deep trees retain the normal copy protocol.
#[pyfunction]
fn snapshot_metadata<'py>(value: &Bound<'py, PyAny>) -> PyResult<Option<Bound<'py, PyAny>>> {
    use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString};

    fn scalar(value: &Bound<'_, PyAny>) -> bool {
        value.is_exact_instance_of::<PyString>()
            || value.is_none()
            || value.is_exact_instance_of::<PyBool>()
            || value.is_exact_instance_of::<PyInt>()
            || value.is_exact_instance_of::<PyFloat>()
    }

    fn walk<'py>(value: &Bound<'py, PyAny>, depth: u8) -> PyResult<Option<Bound<'py, PyAny>>> {
        if depth == 0 {
            return Ok(None);
        }
        if let Ok(map) = value.cast_exact::<PyDict>() {
            let copy = map.copy()?;
            let mut updates = Vec::new();
            for (key, item) in &copy {
                if !key.is_exact_instance_of::<PyString>() {
                    return Ok(None);
                }
                if !scalar(&item) {
                    let Some(child) = walk(&item, depth - 1)? else {
                        return Ok(None);
                    };
                    updates.push((key, child));
                }
            }
            // Assign only after verifying no key can run a custom equality hook.
            for (key, child) in updates {
                copy.set_item(key, child)?;
            }
            Ok(Some(copy.into_any()))
        } else if let Ok(list) = value.cast_exact::<PyList>() {
            let copy = list.get_slice(0, list.len());
            for (i, item) in copy.iter().enumerate() {
                if !scalar(&item) {
                    let Some(child) = walk(&item, depth - 1)? else {
                        return Ok(None);
                    };
                    copy.set_item(i, child)?;
                }
            }
            Ok(Some(copy.into_any()))
        } else {
            Ok(None)
        }
    }
    walk(value, 8)
}

#[pymodule]
fn mnemosyne_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add_function(wrap_pyfunction!(parity_marker, m)?)?;
    m.add_function(wrap_pyfunction!(snapshot_metadata, m)?)?;
    m.add_function(wrap_pyfunction!(tool_events_range, m)?)?;
    m.add_function(wrap_pyfunction!(hashing::hashing_embedding, m)?)?;
    m.add_function(wrap_pyfunction!(hashing::hashing_nonzero, m)?)?;
    m.add_function(wrap_pyfunction!(tokenize::project_separators, m)?)?;
    m.add_class::<tokenize::DateHints>()?;
    m.add_class::<tokenize::SupportLexicon>()?;
    m.add_function(wrap_pyfunction!(tokenize::comparison_row, m)?)?;
    m.add_function(wrap_pyfunction!(tokenize::action_words, m)?)?;
    m.add_function(wrap_pyfunction!(tokenize::numeral_hints, m)?)?;
    m.add_function(wrap_pyfunction!(tokenize::numeric_privacy_hints, m)?)?;
    m.add_function(wrap_pyfunction!(tokenize::tokenize, m)?)?;
    m.add_function(wrap_pyfunction!(tokenize::tokenize_terms, m)?)?;
    m.add_function(wrap_pyfunction!(tokenize::facet_terms, m)?)?;
    m.add_function(wrap_pyfunction!(tokenize::support_groups, m)?)?;
    m.add_function(wrap_pyfunction!(lexical::lexical_score, m)?)?;
    m.add_function(wrap_pyfunction!(lexical::lexical_scan, m)?)?;
    m.add_function(wrap_pyfunction!(lexical::_ln, m)?)?;
    m.add_function(wrap_pyfunction!(dense::cosine, m)?)?;
    m.add_function(wrap_pyfunction!(dense::plain_floats, m)?)?;
    m.add_function(wrap_pyfunction!(dense::unit_vector, m)?)?;
    m.add_function(wrap_pyfunction!(dense::conformal_score, m)?)?;
    m.add_function(wrap_pyfunction!(dense::dense_scan, m)?)?;
    m.add_function(wrap_pyfunction!(dense::dense_scan_packed, m)?)?;
    m.add_function(wrap_pyfunction!(dense::dense_rank_packed, m)?)?;
    m.add_function(wrap_pyfunction!(dense::packed_segment_maxima, m)?)?;
    m.add_function(wrap_pyfunction!(quantized_dense::dense_scan_f32_packed, m)?)?;
    m.add_function(wrap_pyfunction!(quantized_dense::dense_scan_f16_packed, m)?)?;
    m.add_class::<hashing::NativeHashingIndex>()?;
    m.add_class::<lexical::NativeBM25Index>()?;
    m.add_class::<quantized_dense::NativeQuantizedIndex>()?;
    m.add_class::<passage_bm25::NativePassageIndex>()?;
    m.add_function(wrap_pyfunction!(mmr::mmr_select_indices, m)?)?;
    m.add_function(wrap_pyfunction!(mmr::mmr_normalized_indices, m)?)?;
    m.add_function(wrap_pyfunction!(mmr::mmr_plain_indices, m)?)?;
    m.add_function(wrap_pyfunction!(ppr::ppr_power_iteration, m)?)?;
    Ok(())
}

/// Keep scan order for equal scores, including ties across the cutoff.
fn positive_top_k(scores: impl Iterator<Item = f64>, k: usize) -> Vec<(usize, f64)> {
    let mut hits: Vec<_> = scores
        .enumerate()
        .filter_map(|(row, score)| (score > 0.0).then_some((row, score)))
        .collect();
    let rank = |a: &(usize, f64), b: &(usize, f64)| b.1.total_cmp(&a.1).then(a.0.cmp(&b.0));
    if k < hits.len() {
        hits.select_nth_unstable_by(k, rank);
        hits.truncate(k);
    }
    hits.sort_unstable_by(rank);
    hits
}
