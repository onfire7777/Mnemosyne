//! High-throughput SIMD/NEON quantized & f16/f32 dense vector kernels.
//!
//! The storage formats here keep their original precision. These kernels power:
//! - `dense_scan_f32_packed`: NEON/SIMD f32 dot-product scan with rayon.
//! - `dense_scan_f16_packed`: IEEE-754 half-precision f16 decode + dot-product scan.
//! - `NativeQuantizedIndex`: 3-stage binary (u64 POPCNT) -> symmetric int8
//!   (NEON widening i32 MAC) -> f32 shortlist and f64 cosine refinement.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use rayon::prelude::*;

// ---------------------------------------------------------------------------
// Low-level SIMD / portable dot-product kernels
// ---------------------------------------------------------------------------

// Four independent lanes preserve the scalar accumulation order for all
// packed widths, without allocating a decoded f32 buffer per row.
#[inline]
fn dot_decoded(query: &[f32], read: impl Fn(usize) -> f32) -> f32 {
    let mut accum = [0.0f32; 4];
    let mut i = 0;
    while i + 4 <= query.len() {
        for lane in 0..4 {
            accum[lane] += query[i + lane] * read(i + lane);
        }
        i += 4;
    }
    let mut sum = (accum[0] + accum[1]) + (accum[2] + accum[3]);
    while i < query.len() {
        sum += query[i] * read(i);
        i += 1;
    }
    sum
}

#[cfg(any(not(target_arch = "aarch64"), test))]
#[inline]
fn dot_f32_scalar(a: &[f32], b: &[f32]) -> f32 {
    dot_decoded(&a[..a.len().min(b.len())], |i| b[i])
}

#[cfg(target_arch = "aarch64")]
#[inline]
fn dot_f32(a: &[f32], b: &[f32]) -> f32 {
    use std::arch::aarch64::*;
    let n = a.len().min(b.len());
    // SAFETY: aarch64 always supports baseline NEON; bounds checked via `i + 16 <= n` / `i + 4 <= n`.
    unsafe {
        let mut acc0 = vdupq_n_f32(0.0);
        let mut acc1 = vdupq_n_f32(0.0);
        let mut acc2 = vdupq_n_f32(0.0);
        let mut acc3 = vdupq_n_f32(0.0);
        let pa = a.as_ptr();
        let pb = b.as_ptr();
        let mut i = 0usize;
        while i + 16 <= n {
            acc0 = vfmaq_f32(acc0, vld1q_f32(pa.add(i)), vld1q_f32(pb.add(i)));
            acc1 = vfmaq_f32(acc1, vld1q_f32(pa.add(i + 4)), vld1q_f32(pb.add(i + 4)));
            acc2 = vfmaq_f32(acc2, vld1q_f32(pa.add(i + 8)), vld1q_f32(pb.add(i + 8)));
            acc3 = vfmaq_f32(acc3, vld1q_f32(pa.add(i + 12)), vld1q_f32(pb.add(i + 12)));
            i += 16;
        }
        while i + 4 <= n {
            acc0 = vfmaq_f32(acc0, vld1q_f32(pa.add(i)), vld1q_f32(pb.add(i)));
            i += 4;
        }
        let sum_vec = vaddq_f32(vaddq_f32(acc0, acc1), vaddq_f32(acc2, acc3));
        let mut sum = vaddvq_f32(sum_vec);
        while i < n {
            sum += *pa.add(i) * *pb.add(i);
            i += 1;
        }
        sum
    }
}

#[cfg(not(target_arch = "aarch64"))]
#[inline]
fn dot_f32(a: &[f32], b: &[f32]) -> f32 {
    dot_f32_scalar(a, b)
}

fn aligned_f32(bytes: &[u8]) -> Option<&[f32]> {
    // SAFETY: all f32 bit patterns are valid. Borrow only complete, aligned LE words.
    let (prefix, floats, suffix) = unsafe { bytes.align_to::<f32>() };
    (cfg!(target_endian = "little") && prefix.is_empty() && suffix.is_empty()).then_some(floats)
}

#[inline]
fn dot_f32_le_bytes(query: &[f32], row_bytes: &[u8]) -> f32 {
    if let Some(row) = aligned_f32(row_bytes) {
        return dot_f32(query, row);
    }
    dot_decoded(query, |i| {
        f32::from_le_bytes(row_bytes[4 * i..4 * i + 4].try_into().unwrap())
    })
}

/// Exact IEEE-754 binary16 (half) -> binary32 (f32) bit conversion.
#[inline]
pub(crate) fn f16_bits_to_f32(bits: u16) -> f32 {
    let sign = ((bits & 0x8000) as u32) << 16;
    let exp = ((bits >> 10) & 0x1F) as u32;
    let mant = (bits & 0x03FF) as u32;
    let out_bits = if exp == 0 {
        if mant == 0 {
            sign
        } else {
            // Subnormal half-precision value: normalize into f32.
            let mut m = mant;
            let mut e: i32 = -14;
            while (m & 0x0400) == 0 {
                m <<= 1;
                e -= 1;
            }
            m &= 0x03FF;
            sign | (((e + 127) as u32) << 23) | (m << 13)
        }
    } else if exp == 0x1F {
        // Inf or NaN.
        sign | 0x7F80_0000 | (mant << 13)
    } else {
        sign | ((exp + 112) << 23) | (mant << 13)
    };
    f32::from_bits(out_bits)
}

#[inline]
fn dot_f16_le_bytes(query: &[f32], row_f16: &[u8]) -> f32 {
    dot_decoded(query, |i| {
        f16_bits_to_f32(u16::from_le_bytes([row_f16[i * 2], row_f16[i * 2 + 1]]))
    })
}

#[cfg(target_arch = "aarch64")]
#[inline]
fn dot_i8(a: &[i8], b: &[i8]) -> i32 {
    use std::arch::aarch64::*;
    let n = a.len().min(b.len());
    // SAFETY: baseline aarch64 NEON; loop bounds checked via `i + 16 <= n`.
    unsafe {
        let pa = a.as_ptr();
        let pb = b.as_ptr();
        let mut acc0 = vdupq_n_s32(0);
        let mut acc1 = vdupq_n_s32(0);
        let mut i = 0usize;
        while i + 16 <= n {
            let va = vld1q_s8(pa.add(i));
            let vb = vld1q_s8(pb.add(i));
            // Each i8 product fits i16. Widen before summing pairs, including -128 * -128.
            acc0 = vpadalq_s16(acc0, vmull_s8(vget_low_s8(va), vget_low_s8(vb)));
            acc1 = vpadalq_s16(acc1, vmull_high_s8(va, vb));
            i += 16;
        }
        let mut sum = vaddvq_s32(vaddq_s32(acc0, acc1));
        while i < n {
            sum += (*pa.add(i) as i32) * (*pb.add(i) as i32);
            i += 1;
        }
        sum
    }
}

#[cfg(not(target_arch = "aarch64"))]
#[inline]
fn dot_i8(a: &[i8], b: &[i8]) -> i32 {
    let n = a.len().min(b.len());
    let mut s0 = 0i32;
    let mut s1 = 0i32;
    let mut s2 = 0i32;
    let mut s3 = 0i32;
    let mut i = 0usize;
    while i + 4 <= n {
        s0 += (a[i] as i32) * (b[i] as i32);
        s1 += (a[i + 1] as i32) * (b[i + 1] as i32);
        s2 += (a[i + 2] as i32) * (b[i + 2] as i32);
        s3 += (a[i + 3] as i32) * (b[i + 3] as i32);
        i += 4;
    }
    let mut sum = (s0 + s1) + (s2 + s3);
    while i < n {
        sum += (a[i] as i32) * (b[i] as i32);
        i += 1;
    }
    sum
}

#[inline]
fn hamming_u64(a: &[u64], b: &[u64]) -> u32 {
    let mut d = 0u32;
    for (&x, &y) in a.iter().zip(b.iter()) {
        d += (x ^ y).count_ones();
    }
    d
}

/// Pack MSB-first byte-packed sign bits (`np.packbits(..., axis=1)` layout) into `u64` words.
fn pack_row_bytes_to_u64(row_bytes: &[u8], out_words: &mut [u64]) {
    for (word, bytes) in out_words.iter_mut().zip(row_bytes.chunks(8)) {
        let mut padded = [0u8; 8];
        padded[..bytes.len()].copy_from_slice(bytes);
        *word = u64::from_le_bytes(padded);
    }
}

/// Pack sign bits (`v > 0.0`) of an f32 vector in `np.packbits` MSB-first layout into `u64` words.
fn pack_f32_sign_bits_u64(vec: &[f32], bin_u64_stride: usize) -> Vec<u64> {
    let mut words = vec![0u64; bin_u64_stride];
    for (i, &v) in vec.iter().enumerate() {
        if v > 0.0 {
            words[i / 64] |= 1u64 << ((i % 64) ^ 7);
        }
    }
    words
}

// ---------------------------------------------------------------------------
// Packed f32 & f16 dense scan functions
// ---------------------------------------------------------------------------

fn decode_f32(bytes: &[u8]) -> Vec<f32> {
    bytes
        .chunks_exact(4)
        .map(|c| f32::from_le_bytes(c.try_into().unwrap()))
        .collect()
}

fn scan_packed<const BYTES: usize>(
    py: Python<'_>,
    query: &[u8],
    rows: &[u8],
    dims: usize,
    row_mask: &[u8],
    dot: fn(&[f32], &[u8]) -> f32,
) -> PyResult<Vec<Option<f32>>> {
    let q_bytes = dims
        .checked_mul(4)
        .ok_or_else(|| PyValueError::new_err(format!("dims*4 overflows usize (dims = {dims})")))?;
    if query.len() != q_bytes {
        let name = if BYTES == 4 { "query" } else { "query_f32" };
        return Err(PyValueError::new_err(format!(
            "{name} is {} bytes, expected dims*4 = {q_bytes}",
            query.len()
        )));
    }
    let width = dims * BYTES;
    let n = row_mask.len();
    let expected = n.checked_mul(width).ok_or_else(|| {
        PyValueError::new_err(format!(
            "n*dims*{BYTES} overflows usize (n = {n}, dims = {dims})"
        ))
    })?;
    if rows.len() != expected {
        let name = if BYTES == 4 { "rows" } else { "rows_f16" };
        return Err(PyValueError::new_err(format!(
            "{name} is {} bytes, expected n*dims*{BYTES} = {expected}",
            rows.len()
        )));
    }
    let q = decode_f32(query);
    Ok(py.detach(|| {
        let scan =
            |i: usize| (row_mask[i] != 0).then(|| dot(&q, &rows[i * width..(i + 1) * width]));
        if n >= 256 {
            (0..n).into_par_iter().with_min_len(128).map(scan).collect()
        } else {
            (0..n).map(scan).collect()
        }
    }))
}

#[pyfunction]
pub fn dense_scan_f32_packed(
    py: Python<'_>,
    query: &[u8],
    rows: &[u8],
    dims: usize,
    row_mask: &[u8],
) -> PyResult<Vec<Option<f32>>> {
    scan_packed::<4>(py, query, rows, dims, row_mask, dot_f32_le_bytes)
}

#[pyfunction]
pub fn dense_scan_f16_packed(
    py: Python<'_>,
    query_f32: &[u8],
    rows_f16: &[u8],
    dims: usize,
    row_mask: &[u8],
) -> PyResult<Vec<Option<f32>>> {
    scan_packed::<2>(py, query_f32, rows_f16, dims, row_mask, dot_f16_le_bytes)
}

// ---------------------------------------------------------------------------
// NativeQuantizedIndex — zero-per-query-copy 3-stage binary -> int8 -> f32
// ---------------------------------------------------------------------------

// Keep costs compact and in row order. Rescore surviving rows in the same
// order for locality, including every tie on the coarse cutoff.
fn shortlist<T: Send + Copy + PartialOrd>(
    rows: usize,
    pool: &mut Option<Vec<usize>>,
    parallel_at: usize,
    score: impl Fn(usize) -> T + Sync,
    cutoff: impl FnOnce(&mut [T]) -> T,
) {
    let count = pool.as_ref().map_or(rows, Vec::len);
    let row = |i| pool.as_ref().map_or(i, |ids| ids[i]);
    let visit = |i| score(row(i));
    let costs: Vec<T> = if count >= parallel_at {
        (0..count)
            .into_par_iter()
            .with_min_len(256)
            .map(visit)
            .collect()
    } else {
        (0..count).map(visit).collect()
    };
    let limit = cutoff(&mut costs.clone());
    if costs.iter().all(|&x| x <= limit) {
        return;
    }
    let keep: Vec<_> = costs
        .into_iter()
        .enumerate()
        .filter(|&(_, cost)| cost <= limit)
        .map(|(pos, _)| row(pos))
        .collect();
    if keep.len() < count {
        *pool = Some(keep);
    }
}

// Include boundary ties and rows whose score can cross the cutoff on refinement.
fn keep_best(scores: &mut Vec<(usize, f64)>, k: usize, margin: f64) {
    if scores.len() > k {
        let (_, pivot, _) = scores.select_nth_unstable_by(k - 1, |a, b| b.1.total_cmp(&a.1));
        let cutoff = pivot.1 - margin;
        scores.retain(|(_, s)| *s >= cutoff);
    }
}

fn precise_dot(a: &[f32], b: &[f32]) -> f64 {
    // Each f32 product fits exactly in f64. Independent lanes let the compiler
    // vectorize the sum. Compensate only if cancellation could change its sign.
    let mut sums = [0.; 8];
    let mut i = 0;
    while i + 8 <= a.len() {
        for j in 0..8 {
            sums[j] += f64::from(a[i + j]) * f64::from(b[i + j]);
        }
        i += 8;
    }
    let mut dot = sums.into_iter().sum::<f64>();
    for j in i..a.len() {
        dot += f64::from(a[j]) * f64::from(b[j]);
    }
    if dot.abs() <= a.len() as f64 * f64::EPSILON {
        return crate::dense::neumaier_sum(
            a.iter().zip(b).map(|(&x, &y)| f64::from(x) * f64::from(y)),
        );
    }
    dot
}

#[pyclass]
pub struct NativeQuantizedIndex {
    dims: usize,
    bin_u64_stride: usize,
    n_rows: usize,
    binary_u64: Vec<u64>,
    int8_rows: PyBackedBytes,
    scales: Vec<f32>,
    max_scale: f32,
    f32_rows: PyBackedBytes,
}

#[pymethods]
impl NativeQuantizedIndex {
    #[classattr]
    const ADAPTIVE_INT8: bool = true;

    #[classattr]
    const PRECISE_COSINE: bool = true;

    #[staticmethod]
    pub fn from_packed_buffers(
        dims: usize,
        n_rows: usize,
        binary_u8: &[u8],
        int8_u8: PyBackedBytes,
        scales_f32: &[u8],
        f32_bytes: PyBackedBytes,
    ) -> PyResult<Self> {
        if dims == 0 {
            return Err(PyValueError::new_err("dims must be positive"));
        }
        let bin_byte_width = dims.div_ceil(8);
        let bin_u64_stride = dims.div_ceil(64);
        let expected_bin = n_rows
            .checked_mul(bin_byte_width)
            .ok_or_else(|| PyValueError::new_err("binary size overflow"))?;
        let expected_i8 = n_rows
            .checked_mul(dims)
            .ok_or_else(|| PyValueError::new_err("int8 size overflow"))?;
        let expected_scales = n_rows
            .checked_mul(4)
            .ok_or_else(|| PyValueError::new_err("scales size overflow"))?;
        let expected_f32 = expected_i8
            .checked_mul(4)
            .ok_or_else(|| PyValueError::new_err("f32 size overflow"))?;

        for (name, actual, expected) in [
            ("binary_u8", binary_u8.len(), expected_bin),
            ("int8_u8", int8_u8.len(), expected_i8),
            ("scales_f32", scales_f32.len(), expected_scales),
            ("f32_bytes", f32_bytes.len(), expected_f32),
        ] {
            if actual != expected {
                return Err(PyValueError::new_err(format!(
                    "{name} length {actual} != expected {expected}"
                )));
            }
        }

        let mut binary_u64 = vec![0u64; n_rows * bin_u64_stride];
        for row in 0..n_rows {
            let src = &binary_u8[row * bin_byte_width..(row + 1) * bin_byte_width];
            let dst = &mut binary_u64[row * bin_u64_stride..(row + 1) * bin_u64_stride];
            pack_row_bytes_to_u64(src, dst);
        }

        let scales = decode_f32(scales_f32);

        Ok(Self {
            dims,
            bin_u64_stride,
            n_rows,
            binary_u64,
            int8_rows: int8_u8,
            max_scale: scales.iter().copied().fold(0.0, f32::max),
            scales,
            f32_rows: f32_bytes,
        })
    }

    pub fn len(&self) -> usize {
        self.n_rows
    }

    /// Execute exact, int8_rescore, or binary_int8_rescore search returning
    /// `(row_idx, score)` sorted descending by score (ties broken by row_idx).
    #[pyo3(signature = (query_f32, k, mode, allowed_indices, min_score, binary_budget, int8_budget))]
    #[allow(clippy::too_many_arguments)]
    pub fn search(
        &self,
        py: Python<'_>,
        query_f32: &[u8],
        k: usize,
        mode: &str,
        allowed_indices: Option<Vec<usize>>,
        min_score: f64,
        binary_budget: usize,
        int8_budget: usize,
    ) -> PyResult<Vec<(usize, f64)>> {
        if k == 0 || self.n_rows == 0 {
            return Ok(Vec::new());
        }
        let expected_q = self.dims * 4;
        if query_f32.len() != expected_q {
            return Err(PyValueError::new_err(format!(
                "query_f32 length {} != expected {}",
                query_f32.len(),
                expected_q
            )));
        }
        let q = decode_f32(query_f32);
        let dims = self.dims;
        let stride = self.bin_u64_stride;
        let n_rows = self.n_rows;

        Ok(py.detach(|| {
            let mut pool = allowed_indices;
            if let Some(ids) = &mut pool {
                ids.retain(|i| *i < n_rows);
                ids.sort_unstable();
            }
            let decoded;
            let floats = match aligned_f32(&self.f32_rows) {
                Some(rows) => rows,
                None => {
                    decoded = decode_f32(&self.f32_rows);
                    &decoded
                }
            };
            let row = |i: usize| &floats[i * dims..(i + 1) * dims];
            let active = |pool: &Option<Vec<usize>>| pool.as_ref().map_or(n_rows, Vec::len);
            if mode == "binary_int8_rescore" && (1..active(&pool)).contains(&binary_budget) {
                let query = pack_f32_sign_bits_u64(&q, stride);
                shortlist(
                    n_rows,
                    &mut pool,
                    2048,
                    |i| {
                        let row = &self.binary_u64[i * stride..(i + 1) * stride];
                        hamming_u64(row, &query)
                    },
                    |costs| *costs.select_nth_unstable(binary_budget - 1).1,
                );
            }
            if matches!(mode, "int8_rescore" | "binary_int8_rescore")
                && (k..active(&pool)).contains(&int8_budget)
                && dims <= i32::MAX as usize / (128 * 127)
            {
                let q_max = q.iter().fold(0.0f32, |acc, &v| acc.max(v.abs()));
                let scale = if q_max > 1e-8 {
                    q_max / 127.0
                } else {
                    1.0 / 127.0
                };
                let query: Vec<i8> = q
                    .iter()
                    .map(|v| (v / scale).round_ties_even().clamp(-127.0, 127.0) as i8)
                    .collect();
                // A unit vector quantized at step s moves by at most
                // sqrt(dims)*s/2 in L2. Bound both dot-product errors plus
                // the cross term and allow for float32 arithmetic.
                let half = (dims as f32).sqrt() * 0.5001;
                let row_error = half * self.max_scale;
                let query_error = q
                    .iter()
                    .zip(&query)
                    .map(|(&a, &b)| {
                        let diff = a - (b as f32) * scale;
                        diff * diff
                    })
                    .sum::<f32>()
                    .sqrt();
                let error = row_error
                    + query_error
                    + row_error * query_error
                    + 4.0 * dims as f32 * f32::EPSILON;
                // SAFETY: u8 and i8 have identical layout and no invalid bit patterns.
                let (_, signed, _) = unsafe { self.int8_rows.align_to::<i8>() };
                shortlist(
                    n_rows,
                    &mut pool,
                    512,
                    |i| {
                        let row = &signed[i * dims..(i + 1) * dims];
                        -(dot_i8(row, &query) as f32) * (self.scales[i] * scale)
                    },
                    |costs| {
                        let nominal = *costs
                            .select_nth_unstable_by(int8_budget - 1, f32::total_cmp)
                            .1;
                        // Either endpoint can move by the rounding error.
                        let kth = *costs[..int8_budget]
                            .select_nth_unstable_by(k - 1, f32::total_cmp)
                            .1;
                        nominal.max(kth + 2.0 * error)
                    },
                );
            }

            // Both endpoints of a near tie can move when we correct f32 rounding.
            let error = 4.0 * dims as f64 * f64::from(f32::EPSILON);
            let coarse = |pos| {
                let i = pool.as_ref().map_or(pos, |ids| ids[pos]);
                let score = f64::from(dot_f32(&q, row(i)));
                (score > min_score - error).then_some((i, score))
            };
            let count = active(&pool);
            let mut scored = if count >= 512 {
                (0..count)
                    .into_par_iter()
                    .with_min_len(384)
                    .fold(Vec::new, |mut rows, i| {
                        if let Some(hit) = coarse(i) {
                            rows.push(hit)
                        }
                        rows
                    })
                    .map(|mut rows| {
                        keep_best(&mut rows, k, 2.0 * error);
                        rows
                    })
                    .reduce(Vec::new, |mut acc, mut chunk| {
                        acc.append(&mut chunk);
                        acc
                    })
            } else {
                (0..count).filter_map(coarse).collect()
            };
            keep_best(&mut scored, k, 2.0 * error);
            let norm_q = precise_dot(&q, &q);
            let refine = |(i, score): &mut (usize, f64)| {
                let v = row(*i);
                let norm = (norm_q * precise_dot(v, v)).sqrt();
                *score = if norm == 0.0 {
                    0.0
                } else {
                    (precise_dot(&q, v) / norm).clamp(-1.0, 1.0)
                };
            };
            if scored.len() >= 256 {
                scored.par_iter_mut().with_min_len(64).for_each(refine);
            } else {
                scored.iter_mut().for_each(refine);
            }
            scored.retain(|(_, score)| *score > min_score);
            keep_best(&mut scored, k, 0.0);
            scored.sort_unstable_by(|a, b| b.1.total_cmp(&a.1).then(a.0.cmp(&b.0)));
            scored
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn f16_roundtrip_special_and_normal_values() {
        assert_eq!(f16_bits_to_f32(0x0000), 0.0);
        assert_eq!(f16_bits_to_f32(0x3C00), 1.0);
        assert_eq!(f16_bits_to_f32(0xBC00), -1.0);
        assert_eq!(f16_bits_to_f32(0x3800), 0.5);
        assert_eq!(f16_bits_to_f32(0x3400), 0.25);
        assert!(f16_bits_to_f32(0x7C00).is_infinite());
        assert!(f16_bits_to_f32(0x7E00).is_nan());
        // Smallest positive subnormal: 2^-24
        assert!((f16_bits_to_f32(0x0001) - 2.0f32.powi(-24)).abs() < 1e-12);
    }

    #[test]
    fn dot_f32_matches_scalar() {
        let a: Vec<f32> = (0..389).map(|i| ((i as f32) * 0.013).sin()).collect();
        let b: Vec<f32> = (0..389).map(|i| ((i as f32) * 0.017).cos()).collect();
        let fast = dot_f32(&a, &b);
        let scalar = dot_f32_scalar(&a, &b);
        assert!((fast - scalar).abs() < 1e-4, "fast={fast} scalar={scalar}");
    }

    #[test]
    fn dot_i8_matches_scalar() {
        let a: Vec<i8> = (0..389).map(|i| ((i * 37) % 251) as i8).collect();
        let b: Vec<i8> = (0..389).map(|i| ((i * 53) % 251) as i8).collect();
        let expected: i32 = a
            .iter()
            .zip(b.iter())
            .map(|(&x, &y)| (x as i32) * (y as i32))
            .sum();
        assert_eq!(dot_i8(&a, &b), expected);
        for n in [0, 1, 15, 16, 17, 64, 257] {
            let edge = vec![i8::MIN; n];
            assert_eq!(dot_i8(&edge, &edge), 16384 * n as i32);
        }
    }
}
