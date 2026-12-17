//! Bit-identical port of `mnemosyne.text.cosine` (parity note 1) and the
//! per-row dense scan built on it.
//!
//! Pure path: `sum(x * y for x, y in zip(a, b, strict=False))`.
//!
//! CORRECTION to parity note 1 (discovered by the hypothesis suite): since
//! CPython 3.12 (gh-100425), builtin `sum()` over floats is NOT naive
//! sequential accumulation — it is Neumaier (improved Kahan–Babuška)
//! COMPENSATED summation. A naive `acc += x * y` loop diverges by 1 ulp on
//! inputs like `cosine([1.0, 10.0, 2.0], [3.0, 993440926500744.0, 1.0])`.
//! `cosine_seq` therefore ports CPython's float fast path exactly:
//!
//! * start is int 0, so the FIRST product enters via `PyNumber_Add(0, p0)`
//!   => `f = 0.0 + p0` (exact; normalizes -0.0 to +0.0), `c = 0.0`;
//! * each subsequent product `x`: `t = f + x`; `c += (f - t) + x` when
//!   `|f| >= |x|` else `c += (x - t) + f`; `f = t`;
//! * at exhaustion the compensation is folded in ONLY when nonzero and
//!   finite: `if (c && isfinite(c)) f_result += c;`.
//!
//! `zip(strict=False)` = SILENT TRUNCATION to the shorter input; Rust's
//! `zip` truncates identically. Ops used: `+ - * abs` — all inside the
//! kernel float-op allowlist (no fused multiply-add: each `x * y` is one
//! rounded multiply, exactly like the pure generator).

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3::types::{PyFloat, PyList};
use rayon::prelude::*;

/// Only exact floats can be shared between detached vector snapshots.
#[pyfunction]
pub fn plain_floats(values: &Bound<'_, PyList>) -> bool {
    values.iter().all(|v| v.is_exact_instance_of::<PyFloat>())
}

/// Normalize an owned copy of the clipped provider output. Delegate extreme
/// magnitudes to the Python rescaling path shared by both runtimes.
#[pyfunction]
pub fn unit_vector(mut values: Vec<f64>) -> Option<Vec<f64>> {
    let norm = cosine_seq(&values, &values).sqrt();
    if !(1e-150..f64::INFINITY).contains(&norm) {
        return None;
    }
    for x in &mut values {
        *x /= norm;
    }
    Some(values)
}

/// Linear-time order statistic. Any non-plain or non-finite score requires
/// Python's validation path, even if the score would lie outside the quantile.
#[pyfunction]
pub fn conformal_score(values: &Bound<'_, PyList>, index: usize) -> Option<f64> {
    let mut scores = Vec::with_capacity(values.len());
    for value in values.iter() {
        let score = value.cast_exact::<PyFloat>().ok()?.value();
        if !score.is_finite() {
            return None;
        }
        scores.push(score);
    }
    if index >= scores.len() {
        return None;
    }
    let score = *scores.select_nth_unstable_by(index, f64::total_cmp).1;
    Some(if score <= 0.0 { 0.0 } else { score.min(1.0) })
}

/// CPython 3.12 sum() compensation, shared by dense and interleaved sparse dots.
#[derive(Clone, Copy, Default)]
pub(crate) struct CompensatedSum {
    sum: f64,
    correction: f64,
}

impl CompensatedSum {
    #[inline]
    pub(crate) fn add(&mut self, x: f64) {
        let t = self.sum + x;
        self.correction += if self.sum.abs() >= x.abs() {
            (self.sum - t) + x
        } else {
            (x - t) + self.sum
        };
        self.sum = t;
    }

    #[inline]
    pub(crate) fn total(self) -> f64 {
        if self.correction != 0.0 && self.correction.is_finite() {
            self.sum + self.correction
        } else {
            self.sum
        }
    }
}

pub(crate) fn neumaier_sum(prods: impl Iterator<Item = f64>) -> f64 {
    let mut sum = CompensatedSum::default();
    for x in prods {
        sum.add(x);
    }
    sum.total()
}

/// Scalar sequential kernel shared by `cosine`, `dense_scan`, and the MMR
/// kernel (crate-internal). See module docs: exact CPython 3.12 `sum()`
/// Neumaier semantics over the truncating product stream.
pub fn cosine_seq(a: &[f64], b: &[f64]) -> f64 {
    neumaier_sum(a.iter().zip(b.iter()).map(|(x, y)| x * y))
}

/// `cosine_seq` where the row side is little-endian f64 bytes read in place
/// (`f64::from_le_bytes` on 8-byte chunks — a plain load on LE targets, no
/// PyFloat boxing). Same product stream, same Neumaier core.
fn cosine_seq_row_le(query: &[f64], row_le: &[u8]) -> f64 {
    neumaier_sum(
        query
            .iter()
            .zip(row_le.chunks_exact(8))
            .map(|(x, chunk)| x * f64::from_le_bytes(chunk.try_into().expect("8-byte chunk"))),
    )
}

// Only build an offset list when at least three quarters of the query is zero.
fn sparse_terms(query: &[f64], n: usize) -> Option<Vec<(usize, f64)>> {
    if n < 2 || query.len() < 16 || query.iter().filter(|&&x| x != 0.).count() > query.len() / 4 {
        return None;
    }
    Some(
        query
            .iter()
            .enumerate()
            .filter_map(|(i, &x)| (x != 0.).then_some((8 * i, x)))
            .collect(),
    )
}

// Amortize scheduling over approximately 16K products, even on short vectors.
fn rows_per_job(dims: usize) -> usize {
    (16384 / dims.max(1)).max(1)
}

fn f64_at(row: &[u8], offset: usize) -> f64 {
    f64::from_le_bytes(row[offset..offset + 8].try_into().unwrap())
}

// Finite times zero never changes a compensated dot. Check exponents in
// one vectorizable pass: even an infinity at a zero weight produces NaN.
fn packed_dot(query: &[f64], terms: Option<&[(usize, f64)]>, row: &[u8]) -> f64 {
    if let Some(terms) = terms {
        const EXP: u64 = 0x7ff0_0000_0000_0000;
        let nonfinite = row.chunks_exact(8).fold(false, |bad, x| {
            bad | (u64::from_le_bytes(x.try_into().unwrap()) & EXP == EXP)
        });
        if !nonfinite {
            return neumaier_sum(terms.iter().map(|&(offset, x)| x * f64_at(row, offset)));
        }
    }
    cosine_seq_row_le(query, row)
}

// Interleave two independent sums without changing the product order in any row.
fn dot_pair(query: &[f64], rows: &[u8], stride: usize, out: &mut [Option<f64>]) {
    let mut sums = [CompensatedSum::default(); 2];
    for (i, &x) in query.iter().enumerate() {
        for (j, sum) in sums.iter_mut().enumerate() {
            sum.add(x * f64_at(rows, j * stride + i * 8));
        }
    }
    for (result, sum) in out.iter_mut().zip(sums) {
        *result = Some(sum.total());
    }
}

#[pyfunction]
pub fn cosine(a: Vec<f64>, b: Vec<f64>) -> f64 {
    cosine_seq(&a, &b)
}

/// Rayon ACROSS rows only (per plan constraints); each per-row score is the
/// scalar-sequential `cosine_seq`. `None` rows pass through as `None`, and
/// `collect` on the indexed parallel iterator keeps results aligned to input
/// order.
#[pyfunction]
pub fn dense_scan(
    py: Python<'_>,
    query_vec: Vec<f64>,
    rows: Vec<Option<Vec<f64>>>,
) -> Vec<Option<f64>> {
    py.detach(|| {
        rows.par_iter()
            .with_min_len(rows_per_job(query_vec.len()))
            .map(|row| row.as_ref().map(|r| cosine_seq(&query_vec, r)))
            .collect()
    })
}

/// Score each readable source in place. Keep its first highest positive
/// segment, skipping vectors from other embedding widths. Borrowed immutable
/// Python buffers stay alive until the parallel scan finishes.
#[pyfunction]
pub fn packed_segment_maxima(
    py: Python<'_>,
    query: Vec<f64>,
    groups: Vec<Vec<PyBackedBytes>>,
) -> Vec<Option<(usize, f64)>> {
    let width = std::mem::size_of_val(query.as_slice());
    py.detach(|| {
        groups
            .par_iter()
            .map(|rows| {
                let mut best = None;
                let mut high = 0.0;
                for (index, row) in rows.iter().enumerate() {
                    if row.len() == width {
                        let score = cosine_seq_row_le(&query, row);
                        if score > high {
                            high = score;
                            best = Some((index, score));
                        }
                    }
                }
                best
            })
            .collect()
    })
}

type RankedRows = (Vec<(usize, f64)>, Vec<f64>);

/// Keep the full scan in Rust. Sample unmodified evidence scores for
/// calibration, then boost positive parents before the stable cutoff.
/// A segment without a positive parent is ranked separately by the caller.
#[pyfunction]
pub fn dense_rank_packed(
    py: Python<'_>,
    query: &[u8],
    rows: &[u8],
    mask: &[u8],
    k: usize,
    boosts: Vec<(usize, f64)>,
    sample: Vec<usize>,
) -> PyResult<RankedRows> {
    let mut scores = dense_scan_packed(py, query, rows, query.len() / 8, mask)?;
    let invalid = || PyValueError::new_err("invalid packed row position");
    let background = sample
        .into_iter()
        .map(|i| scores.get(i).copied().flatten().ok_or_else(invalid))
        .collect::<PyResult<_>>()?;
    for (i, score) in boosts {
        if let Some(parent) = scores.get_mut(i).ok_or_else(invalid)? {
            if *parent > 0.0 && score > *parent {
                *parent = score;
            }
        }
    }
    let ranked = crate::positive_top_k(scores.into_iter().map(Option::unwrap_or_default), k);
    Ok((ranked, background))
}

/// Packed-bytes `dense_scan`: `query` and `rows` are little-endian f64 buffers
/// (`rows` = n*dims contiguous; masked-out rows are placeholder bytes),
/// `row_mask` is n bytes (nonzero = present, 0 = `None` row). The FFI crossing
/// moves three flat byte buffers instead of n boxed float lists; each present
/// row is scored with the identical Neumaier cosine, rayon ACROSS rows only.
/// Bit-parity with `dense_scan` over equal-dims inputs is hypothesis-proven
/// (tests/test_native_parity.py).
#[pyfunction]
pub fn dense_scan_packed(
    py: Python<'_>,
    query: &[u8],
    rows: &[u8],
    dims: usize,
    row_mask: &[u8],
) -> PyResult<Vec<Option<f64>>> {
    // checked_mul: dims / n are caller-controlled, so the expected-length
    // arithmetic must not wrap on overflow (a wrapped product could make a
    // malformed buffer pass the length checks). Overflow -> ValueError.
    let row_bytes = dims
        .checked_mul(8)
        .ok_or_else(|| PyValueError::new_err(format!("dims*8 overflows usize (dims = {dims})")))?;
    if query.len() != row_bytes {
        return Err(PyValueError::new_err(format!(
            "query is {} bytes, expected dims*8 = {row_bytes}",
            query.len()
        )));
    }
    let n = row_mask.len();
    let expected_rows_len = n.checked_mul(row_bytes).ok_or_else(|| {
        PyValueError::new_err(format!("n*dims*8 overflows usize (n = {n}, dims = {dims})"))
    })?;
    if rows.len() != expected_rows_len {
        return Err(PyValueError::new_err(format!(
            "rows is {} bytes, expected n*dims*8 = {expected_rows_len}",
            rows.len(),
        )));
    }
    let query_vec: Vec<f64> = query
        .chunks_exact(8)
        .map(|chunk| f64::from_le_bytes(chunk.try_into().expect("8-byte chunk")))
        .collect();
    Ok(py.detach(|| {
        let sparse = sparse_terms(&query_vec, n);
        let mut scores = vec![None; n];
        scores
            .par_chunks_mut(2)
            .with_min_len((rows_per_job(dims) / 2).max(1))
            .enumerate()
            .for_each(|(block, dest)| {
                let start = block * 2;
                let mask = &row_mask[start..start + dest.len()];
                let data = &rows[start * row_bytes..(start + dest.len()) * row_bytes];
                if sparse.is_none() && dest.len() == 2 && !mask.contains(&0) {
                    dot_pair(&query_vec, data, row_bytes, dest);
                } else {
                    for (i, result) in dest.iter_mut().enumerate() {
                        if mask[i] != 0 {
                            let row = &data[i * row_bytes..(i + 1) * row_bytes];
                            *result = Some(packed_dot(&query_vec, sparse.as_deref(), row));
                        }
                    }
                }
            });
        scores
    }))
}
