//! Archive defense shared by DOCX/ODT ingestion and EPUB packaging.

use pyo3::exceptions::{PyIOError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use std::collections::HashSet;
use std::fs::{self, File, OpenOptions};
use std::io::{Cursor, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use zip::write::{SimpleFileOptions, ZipWriter};
use zip::{CompressionMethod, DateTime, ZipArchive};

const CHUNK: usize = 64 * 1024;
/// Entries at or below this size are exempt from the ratio check.
const RATIO_FLOOR: u64 = 16 * 1024;

#[derive(Clone, Copy)]
pub struct Limits {
    pub max_total: u64,
    pub max_entry: u64,
    pub max_ratio: f64,
    pub max_entries: usize,
}

impl Default for Limits {
    fn default() -> Self {
        Limits {
            max_total: 250 * 1024 * 1024,
            max_entry: 50 * 1024 * 1024,
            max_ratio: 100.0,
            max_entries: 10_000,
        }
    }
}

type LimitTuple = (u64, u64, f64, usize);

fn limits_from(value: Option<LimitTuple>) -> Limits {
    match value {
        Some((max_total, max_entry, max_ratio, max_entries)) => Limits { max_total, max_entry, max_ratio, max_entries },
        None => Limits::default(),
    }
}

pub fn validate_archive_entry_path(path: &str) -> Result<(), String> {
    if path.is_empty() {
        return Err("Empty archive entry path".into());
    }
    if path.chars().any(|c| c.is_control()) {
        return Err(format!("Control character in archive entry path: {:?}", path));
    }
    let normalized = path.replace('\\', "/");
    if normalized.starts_with('/') {
        return Err(format!("Absolute path not allowed in archive: {}", path));
    }
    let mut components = 0;
    for component in normalized.split('/') {
        if component.is_empty() || component == "." {
            continue;
        }
        if component.contains(':') {
            return Err(format!("Drive or stream specifier not allowed in archive: {}", path));
        }
        if component == ".." || component.trim_end_matches(['.', ' ']).is_empty() {
            return Err(format!("Directory traversal attempt with '..' in: {}", path));
        }
        components += 1;
    }
    if components == 0 {
        return Err(format!("Archive entry path has no name: {}", path));
    }
    Ok(())
}

fn canonical(path: &str) -> String {
    path.replace('\\', "/")
        .split('/')
        .filter(|c| !c.is_empty() && *c != ".")
        .collect::<Vec<_>>()
        .join("/")
}

fn check_entry_size(name: &str, size: u64, compressed: u64, limits: &Limits) -> Result<(), String> {
    if size > limits.max_entry {
        return Err(format!("Entry '{}' uncompressed size {} exceeds {} bytes", name, size, limits.max_entry));
    }
    if size > RATIO_FLOOR {
        let ratio = size as f64 / compressed.max(1) as f64;
        if ratio > limits.max_ratio {
            return Err(format!("Entry '{}' compression ratio {:.1} exceeds {}", name, ratio, limits.max_ratio));
        }
    }
    Ok(())
}

/// Walk every entry, enforcing all limits on both declared and actual sizes.
pub fn walk_archive<R: Read + Seek>(
    mut reader: R,
    limits: &Limits,
    mut sink: impl FnMut(&str, bool, &mut dyn Read) -> Result<u64, String>,
) -> Result<Vec<(String, u64)>, String> {
    let mut magic = [0u8; 4];
    reader.read_exact(&mut magic).map_err(|_| "Not a zip archive".to_string())?;
    if &magic != b"PK\x03\x04" && &magic != b"PK\x05\x06" {
        return Err("Not a zip archive".into());
    }
    reader.seek(SeekFrom::Start(0)).map_err(|e| e.to_string())?;
    let mut archive = ZipArchive::new(reader).map_err(|e| format!("Invalid zip archive: {}", e))?;
    if archive.len() > limits.max_entries {
        return Err(format!("Archive has {} entries, more than the limit of {}", archive.len(), limits.max_entries));
    }
    if archive.has_duplicate_names() {
        return Err("Archive contains duplicate entry names".into());
    }
    if archive.has_overlapping_files().map_err(|e| format!("Invalid zip archive: {}", e))? {
        return Err("Archive contains overlapping entries".into());
    }

    let mut seen = HashSet::new();
    let mut declared_total = 0u64;
    let mut names = Vec::with_capacity(archive.len());
    for index in 0..archive.len() {
        let entry = archive.by_index_data(index).map_err(|e| format!("Invalid zip entry: {}", e))?;
        let name = entry.name().map_err(|e| format!("Invalid zip entry name: {}", e))?.into_owned();
        validate_archive_entry_path(&name)?;
        if !seen.insert(canonical(&name)) {
            return Err(format!("Archive contains duplicate entry path: {}", name));
        }
        if entry.is_symlink() {
            return Err(format!("Symbolic link not allowed in archive: {}", name));
        }
        if entry.encrypted() {
            return Err(format!("Encrypted zip entry not supported: {}", name));
        }
        if !matches!(entry.compression(), CompressionMethod::Stored | CompressionMethod::Deflated) {
            return Err(format!("Unsupported compression method in entry: {}", name));
        }
        check_entry_size(&name, entry.size(), entry.compressed_size(), limits)?;
        declared_total = declared_total.saturating_add(entry.size());
        if declared_total > limits.max_total {
            return Err(format!("Archive total uncompressed size exceeds {} bytes", limits.max_total));
        }
        names.push(name);
    }

    let mut total = 0u64;
    let mut listing = Vec::with_capacity(names.len());
    for (index, name) in names.into_iter().enumerate() {
        let mut entry = archive.by_index(index).map_err(|e| format!("Invalid zip entry '{}': {}", name, e))?;
        let (declared, compressed, is_dir) = (entry.size(), entry.compressed_size(), entry.is_dir());
        let mut guarded = Guarded { inner: &mut entry, name: &name, read: 0, compressed, budget: limits.max_total - total, limits };
        let written = sink(&name, is_dir, &mut guarded)?;
        if written != declared {
            return Err(format!("Entry '{}' size does not match its header", name));
        }
        total += written;
        listing.push((name, written));
    }
    Ok(listing)
}

struct Guarded<'a> {
    inner: &'a mut dyn Read,
    name: &'a str,
    read: u64,
    compressed: u64,
    budget: u64,
    limits: &'a Limits,
}

impl Read for Guarded<'_> {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        let n = self.inner.read(buf)?;
        self.read += n as u64;
        check_entry_size(self.name, self.read, self.compressed, self.limits).map_err(std::io::Error::other)?;
        if self.read > self.budget {
            return Err(std::io::Error::other(format!(
                "Archive total uncompressed size exceeds {} bytes",
                self.limits.max_total
            )));
        }
        Ok(n)
    }
}

fn pump(src: &mut dyn Read, dst: &mut dyn Write) -> Result<u64, String> {
    let mut buf = vec![0u8; CHUNK];
    let mut total = 0u64;
    loop {
        let n = src.read(&mut buf).map_err(|e| format!("Archive read failed: {}", e))?;
        if n == 0 {
            return Ok(total);
        }
        dst.write_all(&buf[..n]).map_err(|e| e.to_string())?;
        total += n as u64;
    }
}

fn open(path: &Path) -> Result<File, String> {
    if !path.is_file() {
        return Err(format!("Archive not found: {}", path.file_name().unwrap_or_default().to_string_lossy()));
    }
    File::open(path).map_err(|e| format!("Cannot open archive: {}", e))
}

pub fn validate<R: Read + Seek>(reader: R, limits: &Limits) -> Result<Vec<(String, u64)>, String> {
    walk_archive(reader, limits, |_, _, src| pump(src, &mut std::io::sink()))
}

static COUNTER: AtomicU64 = AtomicU64::new(0);

fn unique(prefix: &str) -> String {
    let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_nanos()).unwrap_or(0);
    format!(".{}-{}-{}-{}", prefix, std::process::id(), nanos, COUNTER.fetch_add(1, Ordering::Relaxed))
}

/// Extract into a private staging directory first; nothing reaches `dest` unless every entry passes.
pub fn extract(path: &Path, dest: &Path, limits: &Limits) -> Result<(), String> {
    let file = open(path)?;
    let created = !dest.exists();
    fs::create_dir_all(dest).map_err(|e| e.to_string())?;
    let staging = dest.join(unique("staging"));
    fs::create_dir(&staging).map_err(|e| e.to_string())?;
    let mut files: Vec<PathBuf> = Vec::new();
    let result = walk_archive(file, limits, |name, is_dir, src| {
        let relative = PathBuf::from(canonical(name));
        let target = staging.join(&relative);
        if is_dir {
            fs::create_dir_all(&target).map_err(|e| e.to_string())?;
            return pump(src, &mut std::io::sink());
        }
        if let Some(parent) = target.parent() {
            fs::create_dir_all(parent).map_err(|e| e.to_string())?;
        }
        let mut out = OpenOptions::new().write(true).create_new(true).open(&target).map_err(|e| e.to_string())?;
        files.push(relative);
        pump(src, &mut out)
    })
    .and_then(|_| {
        for relative in &files {
            let mut current = dest.to_path_buf();
            for part in relative.components() {
                current.push(part);
                if fs::symlink_metadata(&current).map(|m| m.file_type().is_symlink()).unwrap_or(false) {
                    return Err("Refusing to extract through a symbolic link".to_string());
                }
            }
        }
        for relative in &files {
            let target = dest.join(relative);
            if let Some(parent) = target.parent() {
                fs::create_dir_all(parent).map_err(|e| e.to_string())?;
            }
            fs::rename(staging.join(relative), &target).map_err(|e| e.to_string())?;
        }
        Ok(())
    });
    let _ = fs::remove_dir_all(&staging);
    if result.is_err() && created {
        let _ = fs::remove_dir(dest);
    }
    result
}

fn deflate_entry(writer: &mut ZipWriter<Cursor<Vec<u8>>>, name: &str, data: &[u8], opts: SimpleFileOptions) -> Result<(), String> {
    writer.start_file(name, opts).map_err(|e| e.to_string())?;
    writer.write_all(data).map_err(|e| e.to_string())
}

pub fn build(manifest: Vec<(String, Vec<u8>)>, out: &Path, stamp: Option<(u16, u8, u8, u8, u8, u8)>) -> Result<(), String> {
    let limits = Limits::default();
    if manifest.len() > limits.max_entries {
        return Err(format!("Archive has more than {} entries", limits.max_entries));
    }
    let mut seen = HashSet::new();
    let mut total = 0u64;
    for (name, data) in &manifest {
        validate_archive_entry_path(name)?;
        if !seen.insert(canonical(name)) {
            return Err(format!("Duplicate archive entry: {}", name));
        }
        check_entry_size(name, data.len() as u64, data.len() as u64, &limits)?;
        total += data.len() as u64;
        if total > limits.max_total {
            return Err(format!("Archive total uncompressed size exceeds {} bytes", limits.max_total));
        }
    }

    let mut base = SimpleFileOptions::default();
    let (y, mo, d, h, mi, s) = stamp.unwrap_or((1980, 1, 1, 0, 0, 0));
    base = base.last_modified_time(DateTime::from_date_and_time(y, mo, d, h, mi, s).unwrap_or_default());
    let stored = base.compression_method(CompressionMethod::Stored);
    let deflated = base.compression_method(CompressionMethod::Deflated);

    let mut writer = ZipWriter::new(Cursor::new(Vec::new()));
    let mimetype = manifest.iter().find(|(n, _)| n == "mimetype").map(|(_, c)| c.as_slice()).unwrap_or(b"application/epub+zip");
    deflate_entry(&mut writer, "mimetype", mimetype, stored)?;
    for (name, data) in &manifest {
        if name == "mimetype" {
            continue;
        }
        let mut opts = if [".png", ".jpg", ".jpeg", ".gif"].iter().any(|e| name.ends_with(e)) { stored } else { deflated };
        // Very repetitive markup could exceed our own ratio limit; store it instead.
        if data.len() as u64 > RATIO_FLOOR && opts != stored {
            let mut probe = ZipWriter::new(Cursor::new(Vec::new()));
            deflate_entry(&mut probe, "p", data, deflated)?;
            let compressed = probe.finish().map_err(|e| e.to_string())?.into_inner().len() as u64;
            if check_entry_size(name, data.len() as u64, compressed.saturating_sub(120) * 9 / 10, &limits).is_err() {
                opts = stored;
            }
        }
        deflate_entry(&mut writer, name, data, opts)?;
    }
    let bytes = writer.finish().map_err(|e| e.to_string())?.into_inner();
    validate(Cursor::new(&bytes), &limits)?;

    let parent = match out.parent() {
        Some(p) if !p.as_os_str().is_empty() => p,
        _ => Path::new("."),
    };
    fs::create_dir_all(parent).map_err(|e| e.to_string())?;
    let tmp = parent.join(unique("epub"));
    fs::write(&tmp, &bytes).and_then(|_| fs::rename(&tmp, out)).map_err(|e| {
        let _ = fs::remove_file(&tmp);
        format!("io: {}", e)
    })
}

#[pyfunction]
pub fn check_entry_path(name: &str) -> PyResult<()> {
    validate_archive_entry_path(name).map_err(PyValueError::new_err)
}

#[pyfunction]
#[pyo3(signature = (path, limits=None))]
pub fn validate_zip(py: Python<'_>, path: PathBuf, limits: Option<LimitTuple>) -> PyResult<Vec<(String, u64)>> {
    py.detach(|| validate(open(&path)?, &limits_from(limits))).map_err(PyValueError::new_err)
}

#[pyfunction]
#[pyo3(signature = (path, limits=None))]
pub fn read_zip<'py>(py: Python<'py>, path: PathBuf, limits: Option<LimitTuple>) -> PyResult<Vec<(String, Bound<'py, PyBytes>)>> {
    let entries = py
        .detach(|| {
            let mut entries = Vec::new();
            walk_archive(open(&path)?, &limits_from(limits), |name, is_dir, src| {
                let mut data = Vec::new();
                let n = pump(src, &mut data)?;
                if !is_dir {
                    entries.push((name.to_string(), data));
                }
                Ok(n)
            })?;
            Ok::<_, String>(entries)
        })
        .map_err(PyValueError::new_err)?;
    Ok(entries.into_iter().map(|(n, d)| (n, PyBytes::new(py, &d))).collect())
}

#[pyfunction]
#[pyo3(signature = (path, dest, limits=None))]
pub fn extract_zip(py: Python<'_>, path: PathBuf, dest: PathBuf, limits: Option<LimitTuple>) -> PyResult<()> {
    py.detach(|| extract(&path, &dest, &limits_from(limits))).map_err(PyValueError::new_err)
}

#[pyfunction]
#[pyo3(signature = (manifest, output_path, date_time=None))]
pub fn build_epub_archive(
    py: Python<'_>,
    manifest: Vec<(String, Vec<u8>)>,
    output_path: PathBuf,
    date_time: Option<(u16, u8, u8, u8, u8, u8)>,
) -> PyResult<()> {
    py.detach(|| build(manifest, &output_path, date_time)).map_err(|e| {
        if e.starts_with("io: ") { PyIOError::new_err(e) } else { PyValueError::new_err(e) }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make(entries: &[(&str, &[u8])]) -> Vec<u8> {
        let mut w = ZipWriter::new(Cursor::new(Vec::new()));
        let o = SimpleFileOptions::default().compression_method(CompressionMethod::Deflated);
        for (n, d) in entries {
            deflate_entry(&mut w, n, d, o).unwrap();
        }
        w.finish().unwrap().into_inner()
    }

    fn tmpdir() -> PathBuf {
        let d = std::env::temp_dir().join(unique("test"));
        fs::create_dir_all(&d).unwrap();
        d
    }

    #[test]
    fn paths() {
        for ok in ["mimetype", "META-INF/container.xml", "word/", "a..b.txt"] {
            assert!(validate_archive_entry_path(ok).is_ok(), "{}", ok);
        }
        for bad in ["", "/abs", "C:/win", "C:\\win", "a/../b", "..\\b", "a\0b", ".. /x", "./"] {
            assert!(validate_archive_entry_path(bad).is_err(), "{}", bad);
        }
    }

    #[test]
    fn rejects_hostile_archives() {
        let l = Limits::default();
        assert!(validate(Cursor::new(make(&[("a.txt", b"hello")])), &l).is_ok());
        assert!(validate(Cursor::new(b"not a zip".to_vec()), &l).is_err());
        assert!(validate(Cursor::new(make(&[("../a", b"x")])), &l).is_err());
        assert!(validate(Cursor::new(make(&[("bomb", &vec![0u8; 1 << 20])])), &l).is_err());
        let few = Limits { max_entries: 1, ..l };
        assert!(validate(Cursor::new(make(&[("a", b"x"), ("b", b"y")])), &few).is_err());
        assert!(validate(Cursor::new(make(&[("a/b", b"x"), ("a/./b", b"y")])), &l).is_err());
    }

    #[test]
    fn failed_extract_leaves_nothing() {
        let d = tmpdir();
        let z = d.join("a.zip");
        fs::write(&z, make(&[("a", b"12345"), ("b", b"67890")])).unwrap();
        let l = Limits { max_total: 8, ..Limits::default() };
        assert!(extract(&z, &d.join("out"), &l).is_err());
        assert!(!d.join("out").exists());
        extract(&z, &d.join("out"), &Limits::default()).unwrap();
        assert_eq!(fs::read(d.join("out/b")).unwrap(), b"67890");
        fs::remove_dir_all(d).unwrap();
    }

    #[test]
    fn packaged_output_passes_own_validation() {
        let d = tmpdir();
        let out = d.join("b.epub");
        build(vec![("x.xhtml".into(), vec![b'a'; 1 << 20])], &out, None).unwrap();
        let listing = validate(File::open(&out).unwrap(), &Limits::default()).unwrap();
        assert_eq!(listing[0].0, "mimetype");
        fs::remove_dir_all(d).unwrap();
    }
}
