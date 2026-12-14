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

#[pymodule]
fn mnemosyne_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add_function(wrap_pyfunction!(parity_marker, m)?)?;
    m.add_function(wrap_pyfunction!(hashing::hashing_embedding, m)?)?;
    m.add_function(wrap_pyfunction!(hashing::hashing_nonzero, m)?)?;
    m.add_function(wrap_pyfunction!(tokenize::tokenize, m)?)?;
    m.add_function(wrap_pyfunction!(tokenize::tokenize_terms, m)?)?;
    m.add_function(wrap_pyfunction!(lexical::lexical_score, m)?)?;
    m.add_function(wrap_pyfunction!(lexical::lexical_scan, m)?)?;
    m.add_function(wrap_pyfunction!(lexical::_ln, m)?)?;
    m.add_function(wrap_pyfunction!(dense::cosine, m)?)?;
    m.add_function(wrap_pyfunction!(dense::plain_floats, m)?)?;
    m.add_function(wrap_pyfunction!(dense::unit_vector, m)?)?;
    m.add_function(wrap_pyfunction!(dense::conformal_score, m)?)?;
    m.add_function(wrap_pyfunction!(dense::dense_scan, m)?)?;
    m.add_function(wrap_pyfunction!(dense::dense_scan_packed, m)?)?;
    m.add_function(wrap_pyfunction!(quantized_dense::dense_scan_f32_packed, m)?)?;
    m.add_function(wrap_pyfunction!(quantized_dense::dense_scan_f16_packed, m)?)?;
    m.add_class::<hashing::NativeHashingIndex>()?;
    m.add_class::<lexical::NativeBM25Index>()?;
    m.add_class::<quantized_dense::NativeQuantizedIndex>()?;
    m.add_class::<passage_bm25::NativePassageIndex>()?;
    m.add_function(wrap_pyfunction!(mmr::mmr_select_indices, m)?)?;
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
