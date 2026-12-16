#[path = "../../src/knowledge_path.rs"]
mod knowledge_path;

use std::ffi::OsString;
use std::path::Path;

#[cfg(unix)]
fn decode(bytes: Vec<u8>) -> OsString {
    use std::os::unix::ffi::OsStringExt;
    OsString::from_vec(bytes)
}

#[cfg(windows)]
fn decode(bytes: Vec<u8>) -> OsString {
    use std::os::windows::ffi::OsStringExt;
    assert_eq!(bytes.len() % 2, 0);
    let units: Vec<_> = bytes
        .chunks_exact(2)
        .map(|pair| u16::from_le_bytes([pair[0], pair[1]]))
        .collect();
    OsString::from_wide(&units)
}

#[cfg(unix)]
fn encode(path: &Path) -> Vec<u8> {
    use std::os::unix::ffi::OsStrExt;
    path.as_os_str().as_bytes().to_vec()
}

#[cfg(windows)]
fn encode(path: &Path) -> Vec<u8> {
    use std::os::windows::ffi::OsStrExt;
    path.as_os_str()
        .encode_wide()
        .flat_map(u16::to_le_bytes)
        .collect()
}

fn main() {
    // Hex transports native path units, including NUL and unpaired surrogates.
    let input = std::env::args().nth(1).expect("hex path argument");
    assert_eq!(input.len() % 2, 0);
    let bytes = (0..input.len())
        .step_by(2)
        .map(|index| u8::from_str_radix(&input[index..index + 2], 16).unwrap())
        .collect();
    match knowledge_path::resolve(Path::new(&decode(bytes))) {
        Ok(path) => {
            print!("ok:");
            for byte in encode(&path) {
                print!("{byte:02x}");
            }
            println!();
        }
        Err(error) => println!("error:{}", error.raw_os_error().expect("native error code")),
    }
}
