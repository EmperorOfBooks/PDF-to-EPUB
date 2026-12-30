//! Multi-column reading order and table-grid snapping.
//! `pdf_to_epub/rust_bridge.py` mirrors this algorithm; keep the two in step.

use pyo3::prelude::*;
use pyo3::types::PyDict;
use rayon::prelude::*;
use std::cmp::Ordering;
use std::collections::BTreeMap;

const MAX_DEPTH: usize = 24;

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct BBox {
    pub x0: f64,
    pub y0: f64,
    pub x1: f64,
    pub y1: f64,
}

impl BBox {
    pub fn new(x0: f64, y0: f64, x1: f64, y1: f64) -> Self {
        let f = |v: f64| if v.is_finite() { v } else { 0.0 };
        let (x0, y0, x1, y1) = (f(x0), f(y0), f(x1), f(y1));
        BBox { x0: x0.min(x1), y0: y0.min(y1), x1: x0.max(x1), y1: y0.max(y1) }
    }
    fn width(&self) -> f64 {
        self.x1 - self.x0
    }
}

fn cmp(a: f64, b: f64) -> Ordering {
    a.partial_cmp(&b).unwrap_or(Ordering::Equal)
}

fn gutter(width: f64) -> f64 {
    (width * 0.015).max(8.0)
}

struct Ctx<'a> {
    b: &'a [BBox],
    width: f64,
    rtl: bool,
}

impl Ctx<'_> {
    fn lead(&self, i: usize) -> f64 {
        if self.rtl { -self.b[i].x1 } else { self.b[i].x0 }
    }

    /// Top-to-bottom order; boxes sharing a visual row are ordered along the writing direction.
    fn rows(&self, idx: &[usize]) -> Vec<usize> {
        let mut sorted = idx.to_vec();
        sorted.sort_by(|&i, &j| cmp(self.b[i].y0, self.b[j].y0).then(cmp(self.lead(i), self.lead(j))).then(i.cmp(&j)));
        let mut out = Vec::with_capacity(sorted.len());
        let mut start = 0;
        while start < sorted.len() {
            let first = self.b[sorted[start]];
            let mut end = start + 1;
            while end < sorted.len() {
                let next = self.b[sorted[end]];
                let overlap = first.y1.min(next.y1) - next.y0;
                let shorter = (first.y1 - first.y0).min(next.y1 - next.y0);
                if shorter > 0.0 && overlap >= shorter * 0.5 {
                    end += 1;
                } else {
                    break;
                }
            }
            let row = &mut sorted[start..end];
            row.sort_by(|&i, &j| cmp(self.lead(i), self.lead(j)).then(cmp(self.b[i].y0, self.b[j].y0)).then(i.cmp(&j)));
            out.extend_from_slice(row);
            start = end;
        }
        out
    }

    fn median_width(&self, idx: &[usize]) -> f64 {
        let mut widths: Vec<f64> = idx.iter().map(|&i| self.b[i].width()).collect();
        widths.sort_by(|a, b| cmp(*a, *b));
        if widths.is_empty() { 0.0 } else { widths[widths.len() / 2] }
    }

    /// A head, figure, or full measure line is wider than the columns beside it.
    fn spanning(&self, idx: &[usize]) -> Vec<bool> {
        let typical = self.median_width(idx);
        idx.iter().map(|&i| typical > 0.0 && self.b[i].width() > typical * 1.8).collect()
    }

    /// Split on vertical whitespace. Returns groups left-to-right with their x extents.
    fn split(&self, idx: &[usize]) -> Vec<(f64, f64, Vec<usize>)> {
        let mut sorted = idx.to_vec();
        sorted.sort_by(|&i, &j| cmp(self.b[i].x0, self.b[j].x0).then(cmp(self.b[i].x1, self.b[j].x1)).then(i.cmp(&j)));
        let min_gap = gutter(self.width);
        let mut groups: Vec<(f64, f64, Vec<usize>)> = Vec::new();
        for i in sorted {
            let bx = self.b[i];
            match groups.last_mut() {
                Some(g) if bx.x0 - g.1 < min_gap => {
                    g.1 = g.1.max(bx.x1);
                    g.2.push(i);
                }
                _ => groups.push((bx.x0, bx.x1, vec![i])),
            }
        }
        groups
    }

    fn span(&self, idx: &[usize]) -> (f64, f64) {
        idx.iter().fold((f64::INFINITY, f64::NEG_INFINITY), |(lo, hi), &i| (lo.min(self.b[i].y0), hi.max(self.b[i].y1)))
    }

    /// Columns must be reasonably wide; inside a sub-band they must also sit side by side.
    fn plausible(&self, groups: &[(f64, f64, Vec<usize>)], strict: bool) -> bool {
        if groups.len() < 2 || groups.iter().any(|g| g.1 - g.0 < self.width * 0.08) {
            return false;
        }
        if groups.windows(2).any(|w| w[1].0 < w[0].1 - gutter(self.width)) {
            return false;
        }
        if !strict {
            return true;
        }
        groups.windows(2).all(|w| {
            let (a, b) = (self.span(&w[0].2), self.span(&w[1].2));
            a.1.min(b.1) - a.0.max(b.0) > 0.0
        }) && groups.iter().any(|g| g.2.len() >= 2)
    }

    fn emit(&self, mut groups: Vec<(f64, f64, Vec<usize>)>, depth: usize, out: &mut Vec<usize>) {
        if self.rtl {
            groups.reverse();
        }
        for g in groups {
            self.order(&g.2, depth + 1, out);
        }
    }

    fn order(&self, idx: &[usize], depth: usize, out: &mut Vec<usize>) {
        if idx.len() <= 1 || depth > MAX_DEPTH {
            out.extend(self.rows(idx));
            return;
        }
        let span_flags = self.spanning(idx);
        let narrow: Vec<usize> = idx.iter().copied().zip(span_flags.iter()).filter(|(_, span)| !**span).map(|(i, _)| i).collect();
        let groups = self.split(idx);
        if narrow.len() == idx.len() && self.plausible(&groups, depth > 0) {
            self.emit(groups, depth, out);
            return;
        }
        // Look for columns interrupted by spanning blocks such as a full-width title.
        let candidates = self.split(&narrow);
        if narrow.len() < idx.len() && self.plausible(&candidates, false) {
            let cuts: Vec<f64> = candidates.windows(2).map(|w| (w[0].1 + w[1].0) / 2.0).collect();
            let mut band: Vec<usize> = Vec::new();
            let mut sorted = idx.to_vec();
            sorted.sort_by(|&i, &j| cmp(self.b[i].y0, self.b[j].y0).then(cmp(self.lead(i), self.lead(j))).then(i.cmp(&j)));
            for i in sorted {
                let bx = self.b[i];
                if cuts.iter().any(|&c| bx.x0 < c && bx.x1 > c) {
                    self.flush(&band, depth, out);
                    band.clear();
                    out.push(i);
                } else {
                    band.push(i);
                }
            }
            self.flush(&band, depth, out);
            return;
        }
        if self.plausible(&groups, depth > 0) {
            self.emit(groups, depth, out);
            return;
        }
        out.extend(self.rows(idx));
    }

    fn flush(&self, band: &[usize], depth: usize, out: &mut Vec<usize>) {
        if !band.is_empty() {
            self.order(band, depth + 1, out);
        }
    }
}

fn default_width(b: &[BBox], width: Option<f64>) -> f64 {
    match width {
        Some(w) if w.is_finite() && w > 0.0 => w,
        _ if b.is_empty() => 612.0,
        _ => b.iter().map(|x| x.x1).fold(0.0, f64::max),
    }
}

pub fn reading_order(b: &[BBox], width: Option<f64>, rtl: bool) -> Vec<usize> {
    let ctx = Ctx { b, width: default_width(b, width), rtl };
    let idx: Vec<usize> = (0..b.len()).collect();
    let mut out = Vec::with_capacity(b.len());
    ctx.order(&idx, 0, &mut out);
    out
}

pub fn columns(b: &[BBox], width: f64, rtl: bool) -> Vec<Vec<usize>> {
    let ctx = Ctx { b, width: default_width(b, Some(width)), rtl };
    let idx: Vec<usize> = (0..b.len()).collect();
    let mut groups = ctx.split(&idx);
    if !ctx.plausible(&groups, false) {
        let flags = ctx.spanning(&idx);
        let narrow: Vec<usize> = idx.iter().copied().zip(flags).filter(|(_, span)| !span).map(|(i, _)| i).collect();
        groups = ctx.split(&narrow);
        if !ctx.plausible(&groups, true) {
            return vec![ctx.rows(&idx)];
        }
        for &i in &idx {
            if b[i].width() > ctx.width * 0.5 {
                let k = groups.iter().rposition(|g| g.0 <= b[i].x0).unwrap_or(0);
                groups[k].2.push(i);
            }
        }
    }
    if rtl {
        groups.reverse();
    }
    groups.iter().map(|g| ctx.rows(&g.2)).collect()
}

fn extract(obj: &Bound<'_, PyAny>) -> BBox {
    if let Ok(item) = obj.get_item("bbox") {
        return match item.extract::<Vec<f64>>() {
            Ok(v) if v.len() >= 4 => BBox::new(v[0], v[1], v[2], v[3]),
            _ => BBox::new(0.0, 0.0, 0.0, 0.0),
        };
    }
    let get = |k: &str, d: f64| obj.get_item(k).and_then(|v| v.extract::<f64>()).unwrap_or(d);
    let (x0, y0) = (get("x0", 0.0), get("y0", 0.0));
    BBox::new(x0, y0, get("x1", x0), get("y1", y0))
}

fn pick(py: Python<'_>, objs: &[Py<PyAny>], order: &[usize]) -> Vec<Py<PyAny>> {
    order.iter().map(|&i| objs[i].clone_ref(py)).collect()
}

#[pyfunction]
#[pyo3(signature = (blocks, page_width=None, rtl=false))]
pub fn sort_reading_order(py: Python<'_>, blocks: Vec<Bound<'_, PyAny>>, page_width: Option<f64>, rtl: bool) -> Vec<Py<PyAny>> {
    let boxes: Vec<BBox> = blocks.iter().map(extract).collect();
    let objs: Vec<Py<PyAny>> = blocks.into_iter().map(|o| o.unbind()).collect();
    let order = py.detach(|| reading_order(&boxes, page_width, rtl));
    pick(py, &objs, &order)
}

#[pyfunction]
#[pyo3(signature = (blocks, page_width, rtl=false))]
pub fn detect_columns(py: Python<'_>, blocks: Vec<Bound<'_, PyAny>>, page_width: f64, rtl: bool) -> Vec<Vec<Py<PyAny>>> {
    let boxes: Vec<BBox> = blocks.iter().map(extract).collect();
    let objs: Vec<Py<PyAny>> = blocks.into_iter().map(|o| o.unbind()).collect();
    py.detach(|| columns(&boxes, page_width, rtl)).iter().map(|c| pick(py, &objs, c)).collect()
}

#[pyfunction]
#[pyo3(signature = (pages_blocks, page_width=None, rtl=false, page_widths=None))]
pub fn batch_sort_reading_order(
    py: Python<'_>,
    pages_blocks: Vec<Vec<Bound<'_, PyAny>>>,
    page_width: Option<f64>,
    rtl: bool,
    page_widths: Option<Vec<f64>>,
) -> Vec<Vec<Py<PyAny>>> {
    let boxes: Vec<Vec<BBox>> = pages_blocks.iter().map(|p| p.iter().map(extract).collect()).collect();
    let orders: Vec<Vec<usize>> = py.detach(|| {
        boxes
            .par_iter()
            .enumerate()
            .map(|(n, page)| {
                let w = page_widths.as_ref().and_then(|w| w.get(n).copied()).or(page_width);
                reading_order(page, w, rtl)
            })
            .collect()
    });
    pages_blocks
        .into_iter()
        .zip(orders)
        .map(|(page, order)| order.into_iter().map(|i| page[i].clone().unbind()).collect())
        .collect()
}

fn snap(mut coords: Vec<f64>, tol: f64) -> Vec<f64> {
    coords.sort_by(|a, b| cmp(*a, *b));
    let mut out = Vec::new();
    let (mut sum, mut n) = (0.0, 0usize);
    for v in coords {
        if n > 0 && (v - sum / n as f64).abs() > tol {
            out.push(sum / n as f64);
            sum = 0.0;
            n = 0;
        }
        sum += v;
        n += 1;
    }
    if n > 0 {
        out.push(sum / n as f64);
    }
    out
}

fn closest(bounds: &[f64], v: f64) -> usize {
    let k = bounds.partition_point(|&b| b < v);
    if k == 0 {
        0
    } else if k == bounds.len() || v - bounds[k - 1] <= bounds[k] - v {
        k - 1
    } else {
        k
    }
}

type Meta = (usize, usize, usize, usize);

fn grid(cells: &[BBox], tol: f64) -> (Vec<Vec<usize>>, Vec<Meta>) {
    let xs = snap(cells.iter().flat_map(|c| [c.x0, c.x1]).collect(), tol);
    let ys = snap(cells.iter().flat_map(|c| [c.y0, c.y1]).collect(), tol);
    let mut rows: BTreeMap<usize, Vec<usize>> = BTreeMap::new();
    let mut meta = Vec::with_capacity(cells.len());
    for (i, c) in cells.iter().enumerate() {
        let (col, row) = (closest(&xs, c.x0), closest(&ys, c.y0));
        let colspan = closest(&xs, c.x1).saturating_sub(col).max(1);
        let rowspan = closest(&ys, c.y1).saturating_sub(row).max(1);
        meta.push((row, col, rowspan, colspan));
        rows.entry(row).or_default().push(i);
    }
    let rows = rows
        .into_values()
        .map(|mut r| {
            r.sort_by_key(|&i| meta[i].1);
            r
        })
        .collect();
    (rows, meta)
}

#[pyfunction]
#[pyo3(signature = (cells, tolerance=3.0))]
pub fn reconstruct_table_grid(py: Python<'_>, cells: Vec<Bound<'_, PyAny>>, tolerance: f64) -> PyResult<Vec<Vec<Py<PyAny>>>> {
    let tol = if tolerance > 0.0 { tolerance } else { 3.0 };
    let boxes: Vec<BBox> = cells.iter().map(extract).collect();
    let (rows, meta) = py.detach(|| grid(&boxes, tol));
    for (obj, (row, col, rowspan, colspan)) in cells.iter().zip(meta) {
        if let Ok(d) = obj.cast::<PyDict>() {
            d.set_item("row", row)?;
            d.set_item("col", col)?;
            d.set_item("rowspan", rowspan)?;
            d.set_item("colspan", colspan)?;
        }
    }
    Ok(rows.into_iter().map(|r| r.into_iter().map(|i| cells[i].clone().unbind()).collect()).collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn three_columns() -> Vec<BBox> {
        let mut v = Vec::new();
        for r in 0..3 {
            for c in 0..3 {
                let (x, y) = (40.0 + c as f64 * 180.0, 100.0 + r as f64 * 20.0);
                v.push(BBox::new(x, y, x + 160.0, y + 12.0));
            }
        }
        v
    }

    #[test]
    fn three_columns_ltr_and_rtl() {
        let v = three_columns();
        assert_eq!(reading_order(&v, Some(600.0), false), vec![0, 3, 6, 1, 4, 7, 2, 5, 8]);
        assert_eq!(reading_order(&v, Some(600.0), true), vec![2, 5, 8, 1, 4, 7, 0, 3, 6]);
        assert_eq!(columns(&v, 600.0, false).len(), 3);
    }

    #[test]
    fn spanning_title_and_footer() {
        let mut v = three_columns();
        v.push(BBox::new(40.0, 50.0, 560.0, 80.0));
        v.push(BBox::new(40.0, 300.0, 560.0, 320.0));
        assert_eq!(reading_order(&v, Some(600.0), false), vec![9, 0, 3, 6, 1, 4, 7, 2, 5, 8, 10]);
        assert_eq!(columns(&v, 600.0, false).len(), 3);
    }

    #[test]
    fn single_column() {
        let v = vec![BBox::new(50.0, 130.0, 500.0, 150.0), BBox::new(50.0, 100.0, 500.0, 120.0)];
        assert_eq!(reading_order(&v, None, false), vec![1, 0]);
        assert_eq!(columns(&v, 600.0, false).len(), 1);
    }

    #[test]
    fn table_grid() {
        let (rows, meta) = grid(&[BBox::new(0.0, 0.0, 100.0, 10.0), BBox::new(50.5, 11.0, 100.0, 20.0), BBox::new(0.0, 10.5, 50.0, 20.0)], 2.0);
        assert_eq!(rows, vec![vec![0], vec![2, 1]]);
        assert_eq!(meta[0], (0, 0, 1, 2));
    }
}
