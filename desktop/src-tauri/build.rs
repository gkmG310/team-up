use std::env;
use std::fs;
use std::io::ErrorKind;
use std::path::PathBuf;

const K: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

fn sha256_compress(state: &mut [u32; 8], block: &[u8; 64]) {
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
            .wrapping_add(K[i])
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

fn sha256_hex(data: &[u8]) -> String {
    let mut state: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ];
    let mut chunks = data.chunks_exact(64);
    for chunk in &mut chunks {
        let mut block = [0u8; 64];
        block.copy_from_slice(chunk);
        sha256_compress(&mut state, &block);
    }

    let rem = chunks.remainder();
    let mut block = [0u8; 64];
    block[..rem.len()].copy_from_slice(rem);
    block[rem.len()] = 0x80;
    if rem.len() >= 56 {
        sha256_compress(&mut state, &block);
        block = [0u8; 64];
    }
    let bit_len = (data.len() as u64).wrapping_mul(8);
    block[56..64].copy_from_slice(&bit_len.to_be_bytes());
    sha256_compress(&mut state, &block);

    let mut hex = String::with_capacity(64);
    const HEX_CHARS: &[u8; 16] = b"0123456789abcdef";
    for word in state {
        for byte in word.to_be_bytes() {
            hex.push(HEX_CHARS[(byte >> 4) as usize] as char);
            hex.push(HEX_CHARS[(byte & 0x0f) as usize] as char);
        }
    }
    hex
}

fn skip_ws(bytes: &[u8], i: &mut usize) {
    while *i < bytes.len() && matches!(bytes[*i], b' ' | b'\t' | b'\r' | b'\n') {
        *i += 1;
    }
}

fn parse_json_string(bytes: &[u8], i: &mut usize) -> Option<String> {
    skip_ws(bytes, i);
    if *i >= bytes.len() || bytes[*i] != b'"' {
        return None;
    }
    *i += 1;
    let mut out = String::new();
    while *i < bytes.len() {
        let b = bytes[*i];
        *i += 1;
        match b {
            b'"' => return Some(out),
            b'\\' => {
                if *i >= bytes.len() {
                    return None;
                }
                let esc = bytes[*i];
                *i += 1;
                match esc {
                    b'"' => out.push('"'),
                    b'\\' => out.push('\\'),
                    b'/' => out.push('/'),
                    b'b' => out.push('\u{0008}'),
                    b'f' => out.push('\u{000c}'),
                    b'n' => out.push('\n'),
                    b'r' => out.push('\r'),
                    b't' => out.push('\t'),
                    b'u' => {
                        if *i + 4 > bytes.len() {
                            return None;
                        }
                        *i += 4;
                        out.push('?');
                    }
                    _ => return None,
                }
            }
            _ => out.push(b as char),
        }
    }
    None
}

fn skip_json_value(bytes: &[u8], i: &mut usize) -> Option<()> {
    skip_ws(bytes, i);
    if *i >= bytes.len() {
        return None;
    }
    match bytes[*i] {
        b'"' => {
            parse_json_string(bytes, i)?;
            Some(())
        }
        b'{' => {
            *i += 1;
            skip_ws(bytes, i);
            if *i < bytes.len() && bytes[*i] == b'}' {
                *i += 1;
                return Some(());
            }
            loop {
                parse_json_string(bytes, i)?;
                skip_ws(bytes, i);
                if *i >= bytes.len() || bytes[*i] != b':' {
                    return None;
                }
                *i += 1;
                skip_json_value(bytes, i)?;
                skip_ws(bytes, i);
                if *i >= bytes.len() {
                    return None;
                }
                match bytes[*i] {
                    b',' => *i += 1,
                    b'}' => {
                        *i += 1;
                        return Some(());
                    }
                    _ => return None,
                }
            }
        }
        b'[' => {
            *i += 1;
            skip_ws(bytes, i);
            if *i < bytes.len() && bytes[*i] == b']' {
                *i += 1;
                return Some(());
            }
            loop {
                skip_json_value(bytes, i)?;
                skip_ws(bytes, i);
                if *i >= bytes.len() {
                    return None;
                }
                match bytes[*i] {
                    b',' => *i += 1,
                    b']' => {
                        *i += 1;
                        return Some(());
                    }
                    _ => return None,
                }
            }
        }
        _ => {
            while *i < bytes.len() && !matches!(bytes[*i], b',' | b'}' | b']' | b' ' | b'\t' | b'\r' | b'\n') {
                *i += 1;
            }
            Some(())
        }
    }
}

fn is_json_value_delimiter(byte: Option<&u8>) -> bool {
    matches!(
        byte,
        None | Some(b' ' | b'\t' | b'\r' | b'\n' | b',' | b'}' | b']')
    )
}

fn parse_sidecar_stub_flag(bytes: &[u8]) -> Option<bool> {
    let mut i = 0;
    skip_ws(bytes, &mut i);
    if i >= bytes.len() || bytes[i] != b'{' {
        return None;
    }
    i += 1;
    loop {
        skip_ws(bytes, &mut i);
        if i >= bytes.len() || bytes[i] == b'}' {
            return None;
        }
        let key = parse_json_string(bytes, &mut i)?;
        skip_ws(bytes, &mut i);
        if i >= bytes.len() || bytes[i] != b':' {
            return None;
        }
        i += 1;
        if key == "sidecar" {
            skip_ws(bytes, &mut i);
            if i >= bytes.len() || bytes[i] != b'{' {
                return None;
            }
            i += 1;
            loop {
                skip_ws(bytes, &mut i);
                if i >= bytes.len() || bytes[i] == b'}' {
                    return None;
                }
                let sub_key = parse_json_string(bytes, &mut i)?;
                skip_ws(bytes, &mut i);
                if i >= bytes.len() || bytes[i] != b':' {
                    return None;
                }
                i += 1;
                if sub_key == "stub" {
                    skip_ws(bytes, &mut i);
                    if bytes[i..].starts_with(b"true") && is_json_value_delimiter(bytes.get(i + 4)) {
                        return Some(true);
                    }
                    if bytes[i..].starts_with(b"false") && is_json_value_delimiter(bytes.get(i + 5)) {
                        return Some(false);
                    }
                    return None;
                }
                skip_json_value(bytes, &mut i)?;
                skip_ws(bytes, &mut i);
                if i >= bytes.len() {
                    return None;
                }
                match bytes[i] {
                    b',' => i += 1,
                    b'}' => return None,
                    _ => return None,
                }
            }
        }
        skip_json_value(bytes, &mut i)?;
        skip_ws(bytes, &mut i);
        if i >= bytes.len() {
            return None;
        }
        match bytes[i] {
            b',' => i += 1,
            b'}' => return None,
            _ => return None,
        }
    }
}

fn emit_embedded_manifest_env() {
    println!("cargo:rerun-if-changed=bundled-engine/INTEGRITY.json");

    let manifest_dir = env::var_os("CARGO_MANIFEST_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("."));
    let manifest_path = manifest_dir.join("bundled-engine").join("INTEGRITY.json");

    let meta = match fs::symlink_metadata(&manifest_path) {
        Ok(m) => m,
        Err(err) if err.kind() == ErrorKind::NotFound => {
            println!("cargo:rustc-env=TEAMUP_EMBEDDED_MANIFEST_SHA256=");
            println!("cargo:rustc-env=TEAMUP_EMBEDDED_MANIFEST_STUB=true");
            return;
        }
        Err(err) => {
            panic!(
                "failed to stat {}: {}",
                manifest_path.display(),
                err
            );
        }
    };
    if meta.file_type().is_symlink() || !meta.file_type().is_file() {
        panic!(
            "{} must be a regular file (symlinks and directories are rejected)",
            manifest_path.display()
        );
    }

    let bytes = fs::read(&manifest_path).unwrap_or_else(|err| {
        panic!("failed to read {}: {}", manifest_path.display(), err)
    });
    let digest = sha256_hex(&bytes);
    let is_stub = parse_sidecar_stub_flag(&bytes).unwrap_or_else(|| {
        panic!(
            "{} is corrupt: missing or invalid boolean sidecar.stub field",
            manifest_path.display()
        )
    });
    println!("cargo:rustc-env=TEAMUP_EMBEDDED_MANIFEST_SHA256={}", digest);
    println!(
        "cargo:rustc-env=TEAMUP_EMBEDDED_MANIFEST_STUB={}",
        if is_stub { "true" } else { "false" }
    );
}

fn main() {
    emit_embedded_manifest_env();
    tauri_build::build();
}
