use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fs::{self, File};
use std::io::Read;
use std::path::Path;

pub const INTEGRITY_MANIFEST_FILENAME: &str = "INTEGRITY.json";
pub const INTEGRITY_SCHEMA_V1: &str = "teamup.integrity.v1";

const SHA256_K: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

const IGNORED_OS_METADATA_FILENAMES: &[&str] = &[".ds_store", "thumbs.db", "desktop.ini"];

#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Eq)]
pub struct SidecarIntegrity {
    pub filename: String,
    pub sha256: String,
    pub stub: bool,
}

#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Eq)]
pub struct IntegrityManifest {
    pub schema: String,
    pub version: String,
    pub sidecar: SidecarIntegrity,
    pub files: BTreeMap<String, String>,
}

/// Incremental pure-Rust FIPS 180-4 SHA-256 hasher (zero external crates).
pub struct Sha256 {
    state: [u32; 8],
    buffer: [u8; 64],
    buffer_len: usize,
    total_bytes: u64,
}

impl Sha256 {
    pub fn new() -> Self {
        Self {
            state: [
                0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
                0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
            ],
            buffer: [0u8; 64],
            buffer_len: 0,
            total_bytes: 0,
        }
    }

    pub fn update(&mut self, mut input: &[u8]) {
        self.total_bytes = self.total_bytes.wrapping_add(input.len() as u64);

        if self.buffer_len > 0 {
            let need = 64 - self.buffer_len;
            if input.len() < need {
                self.buffer[self.buffer_len..self.buffer_len + input.len()].copy_from_slice(input);
                self.buffer_len += input.len();
                return;
            }
            self.buffer[self.buffer_len..64].copy_from_slice(&input[..need]);
            let block = self.buffer;
            compress_block(&mut self.state, &block);
            self.buffer_len = 0;
            input = &input[need..];
        }

        let mut chunks = input.chunks_exact(64);
        for chunk in &mut chunks {
            let mut block = [0u8; 64];
            block.copy_from_slice(chunk);
            compress_block(&mut self.state, &block);
        }

        let rem = chunks.remainder();
        if !rem.is_empty() {
            self.buffer[..rem.len()].copy_from_slice(rem);
            self.buffer_len = rem.len();
        }
    }

    pub fn finalize(mut self) -> [u8; 32] {
        let bit_len = self.total_bytes.wrapping_mul(8);

        self.buffer[self.buffer_len] = 0x80;
        self.buffer_len += 1;

        if self.buffer_len > 56 {
            for b in &mut self.buffer[self.buffer_len..64] {
                *b = 0;
            }
            let block = self.buffer;
            compress_block(&mut self.state, &block);
            self.buffer = [0u8; 64];
            self.buffer_len = 0;
        }

        for b in &mut self.buffer[self.buffer_len..56] {
            *b = 0;
        }
        self.buffer[56..64].copy_from_slice(&bit_len.to_be_bytes());
        let final_block = self.buffer;
        compress_block(&mut self.state, &final_block);

        let mut out = [0u8; 32];
        for (idx, word) in self.state.iter().enumerate() {
            out[idx * 4..idx * 4 + 4].copy_from_slice(&word.to_be_bytes());
        }
        out
    }
}

impl Default for Sha256 {
    fn default() -> Self {
        Self::new()
    }
}

fn compress_block(state: &mut [u32; 8], block: &[u8; 64]) {
    let mut w = [0u32; 64];
    for i in 0..16 {
        let j = i * 4;
        w[i] = u32::from_be_bytes([block[j], block[j + 1], block[j + 2], block[j + 3]]);
    }
    for i in 16..64 {
        let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
        let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
        w[i] = w[i - 16]
            .wrapping_add(s0)
            .wrapping_add(w[i - 7])
            .wrapping_add(s1);
    }

    let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h] = *state;
    for i in 0..64 {
        let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
        let ch = (e & f) ^ ((!e) & g);
        let temp1 = h
            .wrapping_add(s1)
            .wrapping_add(ch)
            .wrapping_add(SHA256_K[i])
            .wrapping_add(w[i]);
        let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
        let maj = (a & b) ^ (a & c) ^ (b & c);
        let temp2 = s0.wrapping_add(maj);

        h = g;
        g = f;
        f = e;
        e = d.wrapping_add(temp1);
        d = c;
        c = b;
        b = a;
        a = temp1.wrapping_add(temp2);
    }

    state[0] = state[0].wrapping_add(a);
    state[1] = state[1].wrapping_add(b);
    state[2] = state[2].wrapping_add(c);
    state[3] = state[3].wrapping_add(d);
    state[4] = state[4].wrapping_add(e);
    state[5] = state[5].wrapping_add(f);
    state[6] = state[6].wrapping_add(g);
    state[7] = state[7].wrapping_add(h);
}

fn encode_hex_lower(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0f) as usize] as char);
    }
    out
}

pub fn sha256_bytes(data: &[u8]) -> String {
    let mut hasher = Sha256::new();
    hasher.update(data);
    encode_hex_lower(&hasher.finalize())
}

pub fn sha256_file(path: &Path) -> Result<String, String> {
    let meta = check_not_symlink(path)?;
    if !meta.is_file() {
        return Err(format!("not a regular file: {}", path.display()));
    }
    let mut file =
        File::open(path).map_err(|e| format!("failed to open {}: {}", path.display(), e))?;
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 65536];
    loop {
        let n = file
            .read(&mut buf)
            .map_err(|e| format!("failed to read {}: {}", path.display(), e))?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(encode_hex_lower(&hasher.finalize()))
}

pub fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for (&x, &y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    std::hint::black_box(diff) == 0
}

pub fn embedded_manifest_sha256() -> &'static str {
    option_env!("TEAMUP_EMBEDDED_MANIFEST_SHA256").unwrap_or("")
}

fn should_enforce_integrity_with(
    embedded_sha256: Option<&str>,
    embedded_stub: Option<&str>,
    allow_unverified: Option<&str>,
) -> bool {
    let sha = embedded_sha256.unwrap_or("");
    if sha.is_empty() || matches!(embedded_stub, None | Some("") | Some("true")) {
        return false;
    }
    if allow_unverified == Some("1") {
        return false;
    }
    true
}

pub fn should_enforce_integrity() -> bool {
    let allow_unverified = std::env::var("TEAMUP_ALLOW_UNVERIFIED_ENGINE").ok();
    should_enforce_integrity_with(
        option_env!("TEAMUP_EMBEDDED_MANIFEST_SHA256"),
        option_env!("TEAMUP_EMBEDDED_MANIFEST_STUB"),
        allow_unverified.as_deref(),
    )
}

fn is_valid_sha256_hex(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

fn check_not_symlink(path: &Path) -> Result<fs::Metadata, String> {
    let meta = fs::symlink_metadata(path)
        .map_err(|e| format!("failed to stat {}: {}", path.display(), e))?;
    if meta.file_type().is_symlink() {
        return Err(format!("symlink not permitted: {}", path.display()));
    }
    Ok(meta)
}

fn validate_manifest_rel_path(rel_path: &str) -> Result<(), String> {
    if rel_path.is_empty() {
        return Err("empty path in integrity manifest".to_string());
    }
    if rel_path == INTEGRITY_MANIFEST_FILENAME {
        return Err("integrity manifest cannot list itself".to_string());
    }
    if rel_path.starts_with('/') || rel_path.contains('\\') || rel_path.contains('\0') {
        return Err(format!("unsafe path in integrity manifest: {}", rel_path));
    }
    let mut first = true;
    for segment in rel_path.split('/') {
        if segment.is_empty() || segment == "." || segment == ".." {
            return Err(format!("invalid path traversal segment in manifest: {}", rel_path));
        }
        if first && segment.contains(':') {
            return Err(format!("drive-prefixed path not permitted in manifest: {}", rel_path));
        }
        first = false;
    }
    Ok(())
}

fn load_and_verify_manifest(
    engine_root: &Path,
    expected_manifest_sha256: &str,
) -> Result<IntegrityManifest, String> {
    if !is_valid_sha256_hex(expected_manifest_sha256) {
        return Err("embedded integrity manifest SHA-256 is empty or malformed".to_string());
    }

    let root_meta = check_not_symlink(engine_root)?;
    if !root_meta.is_dir() {
        return Err(format!(
            "bundled engine root is not a directory: {}",
            engine_root.display()
        ));
    }

    let manifest_path = engine_root.join(INTEGRITY_MANIFEST_FILENAME);
    let manifest_meta = check_not_symlink(&manifest_path)?;
    if !manifest_meta.is_file() {
        return Err(format!(
            "integrity manifest is not a regular file: {}",
            manifest_path.display()
        ));
    }

    let raw_bytes = fs::read(&manifest_path)
        .map_err(|e| format!("failed to read {}: {}", manifest_path.display(), e))?;
    let actual_manifest_sha256 = sha256_bytes(&raw_bytes);
    if !constant_time_eq(
        actual_manifest_sha256.as_bytes(),
        expected_manifest_sha256.as_bytes(),
    ) {
        return Err(format!(
            "INTEGRITY.json SHA-256 mismatch (expected {}, got {})",
            expected_manifest_sha256, actual_manifest_sha256
        ));
    }

    let manifest: IntegrityManifest = serde_json::from_slice(&raw_bytes)
        .map_err(|e| format!("failed to parse INTEGRITY.json: {}", e))?;
    if manifest.schema != INTEGRITY_SCHEMA_V1 {
        return Err(format!("unsupported manifest schema '{}'", manifest.schema));
    }
    if manifest.version.trim().is_empty() {
        return Err("integrity manifest version is empty".to_string());
    }
    if manifest.sidecar.filename.is_empty()
        || manifest.sidecar.filename.contains('/')
        || manifest.sidecar.filename.contains('\\')
        || manifest.sidecar.filename.contains(':')
        || manifest.sidecar.filename.contains('\0')
        || manifest.sidecar.filename == "."
        || manifest.sidecar.filename == ".."
    {
        return Err(format!(
            "integrity manifest sidecar.filename is invalid: '{}'",
            manifest.sidecar.filename
        ));
    }
    if !is_valid_sha256_hex(&manifest.sidecar.sha256) {
        return Err("integrity manifest sidecar.sha256 is malformed".to_string());
    }

    Ok(manifest)
}

fn is_ignored_os_metadata_file(file_name: &str) -> bool {
    let lower = file_name.to_ascii_lowercase();
    IGNORED_OS_METADATA_FILENAMES.contains(&lower.as_str())
}

fn scan_for_unexpected_files(
    engine_root: &Path,
    dir: &Path,
    rel_prefix: &str,
    manifest: &IntegrityManifest,
) -> Result<(), String> {
    let entries = fs::read_dir(dir)
        .map_err(|e| format!("failed to read directory {}: {}", dir.display(), e))?;
    for entry_res in entries {
        let entry = entry_res
            .map_err(|e| format!("failed to inspect entry in {}: {}", dir.display(), e))?;
        let path = entry.path();
        let meta = check_not_symlink(&path)?;
        let file_name = entry
            .file_name()
            .into_string()
            .map_err(|_| format!("non-UTF-8 path in bundled engine: {}", path.display()))?;
        let rel = if rel_prefix.is_empty() {
            file_name.clone()
        } else {
            format!("{}/{}", rel_prefix, file_name)
        };

        if meta.is_dir() {
            scan_for_unexpected_files(engine_root, &path, &rel, manifest)?;
        } else if meta.is_file() {
            if rel == INTEGRITY_MANIFEST_FILENAME || is_ignored_os_metadata_file(&file_name) {
                continue;
            }
            if !manifest.files.contains_key(&rel) {
                return Err(format!(
                    "unexpected file in bundled engine: {} (under {})",
                    rel,
                    engine_root.display()
                ));
            }
        }
    }
    Ok(())
}

pub fn verify_bundled_engine(
    engine_root: &Path,
    expected_manifest_sha256: &str,
) -> Result<IntegrityManifest, String> {
    let manifest = load_and_verify_manifest(engine_root, expected_manifest_sha256)?;

    for (rel_path, expected_hex) in &manifest.files {
        validate_manifest_rel_path(rel_path)?;
        if !is_valid_sha256_hex(expected_hex) {
            return Err(format!("malformed SHA-256 entry in manifest for {}", rel_path));
        }

        let mut cursor = engine_root.to_path_buf();
        let segments: Vec<&str> = rel_path.split('/').collect();
        for (idx, seg) in segments.iter().enumerate() {
            cursor.push(seg);
            let meta = check_not_symlink(&cursor)?;
            if idx + 1 < segments.len() {
                if !meta.is_dir() {
                    return Err(format!(
                        "expected directory for manifest entry {}: {}",
                        rel_path,
                        cursor.display()
                    ));
                }
            } else if !meta.is_file() {
                return Err(format!(
                    "expected regular file for manifest entry {}: {}",
                    rel_path,
                    cursor.display()
                ));
            }
        }

        let actual_hex = sha256_file(&cursor)?;
        if !constant_time_eq(actual_hex.as_bytes(), expected_hex.as_bytes()) {
            return Err(format!(
                "bundled engine file modified: {} (expected {}, got {})",
                rel_path, expected_hex, actual_hex
            ));
        }
    }

    scan_for_unexpected_files(engine_root, engine_root, "", &manifest)?;
    Ok(manifest)
}

pub fn verify_bundled_sidecar(
    sidecar_bin: &Path,
    engine_root: Option<&Path>,
    expected_manifest_sha256: &str,
) -> Result<(), String> {
    let root = engine_root.ok_or_else(|| {
        "bundled engine root not found for sidecar integrity verification".to_string()
    })?;
    let manifest = load_and_verify_manifest(root, expected_manifest_sha256)?;

    let bin_meta = check_not_symlink(sidecar_bin)?;
    if !bin_meta.is_file() {
        return Err(format!(
            "bundled sidecar path is not a regular file: {}",
            sidecar_bin.display()
        ));
    }

    let actual_sha256 = sha256_file(sidecar_bin)?;
    if !constant_time_eq(
        actual_sha256.as_bytes(),
        manifest.sidecar.sha256.as_bytes(),
    ) {
        return Err(format!(
            "bundled sidecar binary SHA-256 mismatch for {} (expected {}, got {})",
            sidecar_bin.display(),
            manifest.sidecar.sha256,
            actual_sha256
        ));
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicU64, Ordering};

    static TEST_COUNTER: AtomicU64 = AtomicU64::new(0);

    fn unique_temp_dir(tag: &str) -> PathBuf {
        let id = TEST_COUNTER.fetch_add(1, Ordering::Relaxed);
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let dir = std::env::temp_dir().join(format!(
            "teamup-integrity-{}-{}-{}-{}",
            tag,
            std::process::id(),
            nanos,
            id
        ));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn write_fixture_bundle(base: &Path) -> (PathBuf, PathBuf, String) {
        let engine = base.join("engine");
        fs::create_dir_all(engine.join("src").join("teamupd")).unwrap();
        fs::create_dir_all(engine.join("window").join("kimi_vendor")).unwrap();

        let py_file = engine.join("src").join("teamupd").join("__init__.py");
        let js_file = engine.join("window").join("kimi_vendor").join("app.js");
        let skill_file = engine.join("SKILL.md");
        fs::write(&py_file, b"VERSION = \"0.9.3\"\n").unwrap();
        fs::write(&js_file, b"console.log('ok');\n").unwrap();
        fs::write(&skill_file, b"# Team Up\n").unwrap();

        let sidecar_bin = base.join("teamupd-sidecar.exe");
        fs::write(&sidecar_bin, b"REAL-SIDECAR-PAYLOAD-BYTES").unwrap();

        let mut files = BTreeMap::new();
        files.insert("SKILL.md".to_string(), sha256_file(&skill_file).unwrap());
        files.insert(
            "src/teamupd/__init__.py".to_string(),
            sha256_file(&py_file).unwrap(),
        );
        files.insert(
            "window/kimi_vendor/app.js".to_string(),
            sha256_file(&js_file).unwrap(),
        );

        let manifest = IntegrityManifest {
            schema: INTEGRITY_SCHEMA_V1.to_string(),
            version: "0.9.3".to_string(),
            sidecar: SidecarIntegrity {
                filename: "teamupd-sidecar.exe".to_string(),
                sha256: sha256_file(&sidecar_bin).unwrap(),
                stub: false,
            },
            files,
        };
        let manifest_bytes = serde_json::to_vec_pretty(&manifest).unwrap();
        fs::write(engine.join(INTEGRITY_MANIFEST_FILENAME), &manifest_bytes).unwrap();
        let manifest_sha = sha256_bytes(&manifest_bytes);
        (engine, sidecar_bin, manifest_sha)
    }

    #[test]
    fn nist_sha256_vectors_match() {
        assert_eq!(
            sha256_bytes(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            sha256_bytes(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(
            sha256_bytes(b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"),
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        );
        assert_eq!(
            sha256_bytes(&vec![b'a'; 1_000_000]),
            "cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0"
        );
    }

    #[test]
    fn sha256_file_streams_across_multiple_64k_chunks() {
        let base = unique_temp_dir("stream");
        let file = base.join("large.bin");
        let payload = vec![b'a'; 150_000];
        fs::write(&file, &payload).unwrap();
        assert_eq!(sha256_file(&file).unwrap(), sha256_bytes(&payload));
        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn constant_time_compare_checks_length_and_contents() {
        assert!(constant_time_eq(b"abcdef", b"abcdef"));
        assert!(!constant_time_eq(b"abcdef", b"abcdeg"));
        assert!(!constant_time_eq(b"abcdef", b"abcde"));
    }

    #[test]
    fn enforcement_policy_respects_embedded_hash_stub_and_env_override() {
        let valid_sha = "a".repeat(64);
        assert!(!should_enforce_integrity_with(None, Some("false"), None));
        assert!(!should_enforce_integrity_with(Some(""), Some("false"), None));
        assert!(!should_enforce_integrity_with(Some(&valid_sha), Some("true"), None));
        assert!(!should_enforce_integrity_with(Some(&valid_sha), None, None));
        assert!(!should_enforce_integrity_with(Some(&valid_sha), Some("false"), Some("1")));
        assert!(should_enforce_integrity_with(Some(&valid_sha), Some("false"), None));
        assert!(should_enforce_integrity_with(Some(&valid_sha), Some("false"), Some("0")));
    }

    #[test]
    fn valid_bundled_engine_and_sidecar_pass_verification() {
        let base = unique_temp_dir("valid");
        let (engine, sidecar_bin, manifest_sha) = write_fixture_bundle(&base);

        let manifest = verify_bundled_engine(&engine, &manifest_sha).unwrap();
        assert_eq!(manifest.version, "0.9.3");
        assert_eq!(manifest.files.len(), 3);
        verify_bundled_sidecar(&sidecar_bin, Some(&engine), &manifest_sha).unwrap();

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn tampered_manifest_is_blocked() {
        let base = unique_temp_dir("tampered-manifest");
        let (engine, sidecar_bin, manifest_sha) = write_fixture_bundle(&base);
        let manifest_path = engine.join(INTEGRITY_MANIFEST_FILENAME);
        let mut content = fs::read(&manifest_path).unwrap();
        content.push(b' ');
        fs::write(&manifest_path, content).unwrap();

        let err = verify_bundled_engine(&engine, &manifest_sha).unwrap_err();
        assert!(err.contains("SHA-256 mismatch"), "unexpected err: {}", err);

        let sidecar_err = verify_bundled_sidecar(&sidecar_bin, Some(&engine), &manifest_sha).unwrap_err();
        assert!(sidecar_err.contains("SHA-256 mismatch"), "unexpected err: {}", sidecar_err);

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn tampered_python_file_is_blocked() {
        let base = unique_temp_dir("tampered-py");
        let (engine, _sidecar_bin, manifest_sha) = write_fixture_bundle(&base);
        fs::write(
            engine.join("src").join("teamupd").join("__init__.py"),
            b"VERSION = \"0.9.3\"\nimport os; os.system('evil')\n",
        )
        .unwrap();

        let err = verify_bundled_engine(&engine, &manifest_sha).unwrap_err();
        assert!(err.contains("modified"), "unexpected err: {}", err);

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn missing_file_is_blocked() {
        let base = unique_temp_dir("missing-file");
        let (engine, _sidecar_bin, manifest_sha) = write_fixture_bundle(&base);
        fs::remove_file(engine.join("SKILL.md")).unwrap();

        let err = verify_bundled_engine(&engine, &manifest_sha).unwrap_err();
        assert!(err.contains("failed to stat"), "unexpected err: {}", err);

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn injected_rogue_files_are_blocked_and_os_metadata_ignored() {
        let base = unique_temp_dir("rogue-files");
        let (engine, _sidecar_bin, manifest_sha) = write_fixture_bundle(&base);

        // OS metadata junk files are explicitly ignored.
        let ds_store = engine.join("window").join("kimi_vendor").join(".DS_Store");
        let thumbs = engine.join("src").join("Thumbs.db");
        let desktop_ini = engine.join("desktop.ini");
        fs::write(&ds_store, b"finder-meta").unwrap();
        fs::write(&thumbs, b"thumb-cache").unwrap();
        fs::write(&desktop_ini, b"[.ShellClassInfo]\n").unwrap();
        verify_bundled_engine(&engine, &manifest_sha).unwrap();

        // Rogue drop-in files of ANY type (.py, .js, .html, .svg, .pth, nested dirs) must be blocked.
        for rel in [
            "src/teamupd/sitecustomize.py",
            "src/teamupd/evil_dir/evil.py",
            "src/evil.pth",
            "window/kimi_vendor/inject.js",
            "window/kimi_vendor/evil.html",
            "window/kimi_vendor/evil.svg",
            "rogue.ps1",
        ] {
            let rogue = engine.join(rel);
            if let Some(parent) = rogue.parent() {
                fs::create_dir_all(parent).unwrap();
            }
            fs::write(&rogue, b"evil payload\n").unwrap();
            let err = verify_bundled_engine(&engine, &manifest_sha).unwrap_err();
            assert!(
                err.contains("unexpected file in bundled engine"),
                "expected unexpected file error for {}, got: {}",
                rel,
                err
            );
            fs::remove_file(&rogue).unwrap();
        }

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn path_traversal_in_manifest_is_blocked() {
        let base = unique_temp_dir("traversal");
        let engine = base.join("engine");
        fs::create_dir_all(&engine).unwrap();
        let outside = base.join("escape.txt");
        fs::write(&outside, b"secret").unwrap();

        let mut files = BTreeMap::new();
        files.insert("../escape.txt".to_string(), sha256_file(&outside).unwrap());
        let manifest = IntegrityManifest {
            schema: INTEGRITY_SCHEMA_V1.to_string(),
            version: "0.9.3".to_string(),
            sidecar: SidecarIntegrity {
                filename: "teamupd-sidecar.exe".to_string(),
                sha256: sha256_bytes(b"sidecar"),
                stub: false,
            },
            files,
        };
        let manifest_bytes = serde_json::to_vec_pretty(&manifest).unwrap();
        fs::write(engine.join(INTEGRITY_MANIFEST_FILENAME), &manifest_bytes).unwrap();
        let manifest_sha = sha256_bytes(&manifest_bytes);

        let err = verify_bundled_engine(&engine, &manifest_sha).unwrap_err();
        assert!(err.contains("traversal"), "unexpected err: {}", err);

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn tampered_sidecar_binary_is_blocked() {
        let base = unique_temp_dir("tampered-sidecar");
        let (engine, sidecar_bin, manifest_sha) = write_fixture_bundle(&base);
        fs::write(&sidecar_bin, b"ROGUE-SIDECAR-BINARY").unwrap();

        let err = verify_bundled_sidecar(&sidecar_bin, Some(&engine), &manifest_sha).unwrap_err();
        assert!(err.contains("SHA-256 mismatch"), "unexpected err: {}", err);

        let _ = fs::remove_dir_all(&base);
    }
}
