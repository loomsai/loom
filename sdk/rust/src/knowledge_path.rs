use std::io;
use std::path::{Path, PathBuf};

pub(crate) fn resolve(path: &Path) -> io::Result<PathBuf> {
    platform::resolve(path)
}

#[cfg(any(windows, test))]
mod windows_reparse {
    use super::io;

    pub(super) fn target(bytes: &[u8]) -> io::Result<Vec<u16>> {
        let invalid = || io::Error::from_raw_os_error(4392);
        let word = |offset: usize| {
            let value = bytes.get(offset..offset + 2).ok_or_else(invalid)?;
            Ok::<_, io::Error>(u16::from_le_bytes([value[0], value[1]]) as usize)
        };
        let tag = bytes.get(..4).ok_or_else(invalid)?;
        let tag = u32::from_le_bytes([tag[0], tag[1], tag[2], tag[3]]);
        let header = match tag {
            0xa000000c => 20,
            0xa0000003 => 16,
            _ => return Err(io::Error::from_raw_os_error(4390)),
        };
        let end = 8 + word(4)?;
        if end < header || end > bytes.len() {
            return Err(invalid());
        }
        let offset = word(8)?;
        let length = word(10)?;
        if offset % 2 != 0 || length % 2 != 0 {
            return Err(invalid());
        }
        let start = header + offset;
        let name = bytes
            .get(start..start + length)
            .filter(|_| start + length <= end)
            .ok_or_else(invalid)?;
        let mut target: Vec<_> = name
            .chunks_exact(2)
            .map(|pair| u16::from_le_bytes([pair[0], pair[1]]))
            .collect();
        // CPython exposes the substitute name without std's user-path conversion.
        if target.len() > 4 && target.starts_with(&[92, 63, 63, 92]) {
            target[1] = 92;
        }
        Ok(target)
    }

    #[cfg(test)]
    mod tests {
        use super::*;

        fn payload(tag: u32, name: &[u16]) -> Vec<u8> {
            let header = if tag == 0xa000000c { 20 } else { 16 };
            let mut bytes = vec![0; header];
            bytes[..4].copy_from_slice(&tag.to_le_bytes());
            bytes[4..6].copy_from_slice(&((header - 8 + name.len() * 2) as u16).to_le_bytes());
            bytes[10..12].copy_from_slice(&((name.len() * 2) as u16).to_le_bytes());
            for unit in name {
                bytes.extend_from_slice(&unit.to_le_bytes());
            }
            bytes
        }

        #[test]
        fn absolute_targets_keep_verbatim_drive_and_unc_prefixes() {
            for (input, expected) in [
                (r"\??\C:\missing.md", r"\\?\C:\missing.md"),
                (
                    r"\??\UNC\server\share\missing.md",
                    r"\\?\UNC\server\share\missing.md",
                ),
            ] {
                for tag in [0xa000000c, 0xa0000003] {
                    assert_eq!(
                        target(&payload(tag, &input.encode_utf16().collect::<Vec<_>>())).unwrap(),
                        expected.encode_utf16().collect::<Vec<_>>()
                    );
                }
            }
        }

        #[test]
        fn relative_targets_and_unpaired_surrogates_are_preserved() {
            for name in [
                r"..\target.md".encode_utf16().collect(),
                vec![0xd800, 92, 97],
            ] {
                assert_eq!(target(&payload(0xa000000c, &name)).unwrap(), name);
            }
        }

        #[test]
        fn substitute_name_offset_is_relative_to_the_path_buffer() {
            let mut bytes = payload(0xa000000c, &[97, 98, 99]);
            bytes[8..10].copy_from_slice(&2u16.to_le_bytes());
            bytes[10..12].copy_from_slice(&4u16.to_le_bytes());
            assert_eq!(target(&bytes).unwrap(), vec![98, 99]);
        }

        #[test]
        fn malformed_reparse_data_is_rejected_before_decoding() {
            let valid = payload(0xa000000c, &[97, 98]);
            for length in 0..valid.len() {
                assert!(target(&valid[..length]).is_err());
            }
            for (field, value) in [(4, 0), (4, 65535), (8, 1), (8, 65534), (10, 1), (10, 65534)] {
                let mut bytes = valid.clone();
                bytes[field..field + 2].copy_from_slice(&(value as u16).to_le_bytes());
                assert_eq!(target(&bytes).unwrap_err().raw_os_error(), Some(4392));
            }
            let mut unknown = valid;
            unknown[..4].copy_from_slice(&0u32.to_le_bytes());
            assert_eq!(target(&unknown).unwrap_err().raw_os_error(), Some(4390));
        }
    }
}

#[cfg(unix)]
mod platform {
    use super::*;
    use std::collections::HashMap;
    use std::ffi::OsString;
    use std::os::unix::ffi::{OsStrExt, OsStringExt};

    enum Part {
        Name(OsString),
        Resolved(PathBuf),
    }

    fn parts(path: &Path) -> impl DoubleEndedIterator<Item = Part> + '_ {
        path.as_os_str()
            .as_bytes()
            .split(|byte| *byte == b'/')
            .map(|part| Part::Name(OsString::from_vec(part.to_vec())))
    }

    pub(super) fn resolve(input: &Path) -> io::Result<PathBuf> {
        resolve_with(
            input,
            |path| Ok(std::fs::symlink_metadata(path)?.file_type().is_symlink()),
            |path| std::fs::read_link(path),
        )
    }

    fn resolve_with(
        input: &Path,
        mut is_link: impl FnMut(&Path) -> io::Result<bool>,
        mut read_link: impl FnMut(&Path) -> io::Result<PathBuf>,
    ) -> io::Result<PathBuf> {
        let mut path = if input.is_absolute() {
            PathBuf::from("/")
        } else {
            std::env::current_dir()?
        };
        let mut rest: Vec<_> = parts(input).rev().collect();
        let mut seen: HashMap<PathBuf, Option<PathBuf>> = HashMap::new();

        // Completion markers cache a target only after its own links are resolved.
        while let Some(part) = rest.pop() {
            let name = match part {
                Part::Resolved(link) => {
                    seen.insert(link, Some(path.clone()));
                    continue;
                }
                Part::Name(name) => name,
            };
            if name.is_empty() || name == "." {
                continue;
            }
            if name == ".." {
                path.pop();
                continue;
            }
            let next = path.join(name);
            match is_link(&next) {
                Ok(true) => {
                    if let Some(cached) = seen.get(&next) {
                        path = cached.as_ref().unwrap_or(&next).clone();
                        continue;
                    }
                    let target = match read_link(&next) {
                        Ok(target) => target,
                        Err(_) => {
                            path = next;
                            continue;
                        }
                    };
                    seen.insert(next.clone(), None);
                    rest.push(Part::Resolved(next));
                    if target.is_absolute() {
                        path = PathBuf::from("/");
                    }
                    rest.extend(parts(&target).rev());
                }
                // Non-strict resolution ignores traversal errors, not CWD errors.
                Ok(false) | Err(_) => path = next,
            }
        }
        Ok(path)
    }

    #[cfg(test)]
    mod tests {
        use super::*;

        #[test]
        fn traversal_errors_keep_processing_parents_and_links() {
            for kind in [
                io::ErrorKind::NotFound,
                io::ErrorKind::PermissionDenied,
                io::ErrorKind::NotADirectory,
                io::ErrorKind::Other,
            ] {
                let result = resolve_with(
                    Path::new("/blocked/../link/file"),
                    |path| {
                        if path == Path::new("/blocked") {
                            Err(io::Error::from(kind))
                        } else {
                            Ok(path == Path::new("/link"))
                        }
                    },
                    |_| Ok(PathBuf::from("/target")),
                )
                .unwrap();
                assert_eq!(result, Path::new("/target/file"));
            }
        }

        #[test]
        fn readlink_failure_does_not_mark_a_link_as_resolved() {
            let mut calls = 0;
            let result = resolve_with(
                Path::new("/link/../link/file"),
                |path| Ok(path == Path::new("/link")),
                |_| {
                    calls += 1;
                    if calls == 1 {
                        Err(io::Error::from(io::ErrorKind::PermissionDenied))
                    } else {
                        Ok(PathBuf::from("/target"))
                    }
                },
            )
            .unwrap();
            assert_eq!(calls, 2);
            assert_eq!(result, Path::new("/target/file"));
        }

        #[test]
        fn completed_links_are_cached_but_still_checked_with_lstat() {
            let mut stats = 0;
            let mut reads = 0;
            let result = resolve_with(
                Path::new("/link/../link/file"),
                |path| {
                    if path == Path::new("/link") {
                        stats += 1;
                        Ok(true)
                    } else {
                        Ok(false)
                    }
                },
                |_| {
                    reads += 1;
                    assert_eq!(reads, 1);
                    Ok(PathBuf::from("/target"))
                },
            )
            .unwrap();
            assert_eq!(stats, 2);
            assert_eq!(reads, 1);
            assert_eq!(result, Path::new("/target/file"));
        }
    }
}

#[cfg(windows)]
mod platform {
    use super::*;
    use std::collections::HashSet;
    use std::ffi::OsString;
    use std::os::windows::ffi::{OsStrExt, OsStringExt};

    const SEP: u16 = b'\\' as u16;
    const PREFIX: &[u16] = &[SEP, SEP, b'?' as u16, SEP];
    const UNC_PREFIX: &[u16] = &[
        SEP,
        SEP,
        b'?' as u16,
        SEP,
        b'U' as u16,
        b'N' as u16,
        b'C' as u16,
        SEP,
    ];

    fn wide(path: &Path) -> Vec<u16> {
        path.as_os_str().encode_wide().collect()
    }

    fn path(value: &[u16]) -> PathBuf {
        PathBuf::from(OsString::from_wide(value))
    }

    fn lower(value: &[u16]) -> Vec<u16> {
        // Keep unpaired surrogates intact while applying Unicode lowercase.
        char::decode_utf16(value.iter().copied())
            .flat_map(|value| match value {
                Ok(value) => value
                    .to_lowercase()
                    .flat_map(|value| {
                        let mut buffer = [0; 2];
                        value.encode_utf16(&mut buffer).to_vec()
                    })
                    .collect::<Vec<_>>(),
                Err(value) => vec![value.unpaired_surrogate()],
            })
            .collect()
    }

    fn splitroot(value: &[u16]) -> (&[u16], &[u16], &[u16]) {
        if value.starts_with(&[SEP, SEP]) {
            let start = if lower(value.get(..8).unwrap_or(&[])) == lower(UNC_PREFIX) {
                8
            } else {
                2
            };
            let end = value[start..]
                .iter()
                .position(|value| *value == SEP)
                .and_then(|first| {
                    let first = first + start;
                    value[first + 1..]
                        .iter()
                        .position(|value| *value == SEP)
                        .map(|second| second + first + 1)
                });
            return match end {
                Some(end) => (&value[..end], &value[end..end + 1], &value[end + 1..]),
                None => (value, &[], &[]),
            };
        }
        if value.first() == Some(&SEP) {
            return (&[], &value[..1], &value[1..]);
        }
        if value.get(1) == Some(&(b':' as u16)) {
            return if value.get(2) == Some(&SEP) {
                (&value[..2], &value[2..3], &value[3..])
            } else {
                (&value[..2], &[], &value[2..])
            };
        }
        (&[], &[], value)
    }

    fn normalize(value: &[u16]) -> Vec<u16> {
        let value: Vec<_> = value
            .iter()
            .map(|value| if *value == b'/' as u16 { SEP } else { *value })
            .collect();
        let (drive, root, tail) = splitroot(&value);
        let dot = &[b'.' as u16];
        let parent = &[b'.' as u16, b'.' as u16];
        let mut parts: Vec<&[u16]> = Vec::new();
        for part in tail.split(|value| *value == SEP) {
            if part.is_empty() || part == dot {
                continue;
            }
            if part == parent {
                if parts.last().is_some_and(|part| *part != parent) {
                    parts.pop();
                    continue;
                }
                if !root.is_empty() && parts.is_empty() {
                    continue;
                }
            }
            parts.push(part);
        }
        let mut result = [drive, root].concat();
        for (index, part) in parts.iter().enumerate() {
            if index != 0 {
                result.push(SEP);
            }
            result.extend_from_slice(part);
        }
        if result.is_empty() {
            result.extend_from_slice(dot);
        }
        result
    }

    fn join(base: &[u16], tail: &[u16]) -> Vec<u16> {
        let (drive, root, base_tail) = splitroot(base);
        let (new_drive, new_root, new_tail) = splitroot(tail);
        if !new_root.is_empty() {
            return [
                if !new_drive.is_empty() || drive.is_empty() {
                    new_drive
                } else {
                    drive
                },
                new_root,
                new_tail,
            ]
            .concat();
        }
        if !new_drive.is_empty() && lower(new_drive) != lower(drive) {
            return tail.to_vec();
        }
        let drive = if new_drive.is_empty() {
            drive
        } else {
            new_drive
        };
        let mut result = [drive, root, base_tail].concat();
        if !base_tail.is_empty()
            || (!new_tail.is_empty()
                && root.is_empty()
                && !drive.is_empty()
                && drive.last() != Some(&(b':' as u16)))
        {
            result.push(SEP);
        }
        result.extend_from_slice(new_tail);
        result
    }

    fn split(value: &[u16]) -> (Vec<u16>, Vec<u16>) {
        let (drive, root, tail) = splitroot(value);
        let index = tail
            .iter()
            .rposition(|value| *value == SEP)
            .map_or(0, |index| index + 1);
        let mut head = [drive, root, &tail[..index]].concat();
        while head.len() > drive.len() + root.len() && head.last() == Some(&SEP) {
            head.pop();
        }
        (head, tail[index..].to_vec())
    }

    fn normcase(value: &[u16]) -> io::Result<Vec<u16>> {
        #[link(name = "kernel32")]
        unsafe extern "system" {
            fn LCMapStringEx(
                locale: *const u16,
                flags: u32,
                source: *const u16,
                source_length: i32,
                target: *mut u16,
                target_length: i32,
                version: *const std::ffi::c_void,
                reserved: *const std::ffi::c_void,
                parameter: isize,
            ) -> i32;
        }
        if value.is_empty() {
            return Ok(Vec::new());
        }
        let value: Vec<_> = value
            .iter()
            .map(|value| if *value == b'/' as u16 { SEP } else { *value })
            .collect();
        let length = i32::try_from(value.len())
            .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "path is too long"))?;
        let locale = [0u16];
        let map = |target: *mut u16, target_length: i32| {
            // The explicit length excludes NUL termination; the invariant locale is "".
            unsafe {
                LCMapStringEx(
                    locale.as_ptr(),
                    0x100,
                    value.as_ptr(),
                    length,
                    target,
                    target_length,
                    std::ptr::null(),
                    std::ptr::null(),
                    0,
                )
            }
        };
        let length = map(std::ptr::null_mut(), 0);
        if length == 0 {
            return Err(io::Error::last_os_error());
        }
        let mut result = vec![0; length as usize];
        if map(result.as_mut_ptr(), length) == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(result)
    }

    fn final_path(value: &[u16]) -> io::Result<Vec<u16>> {
        use std::ffi::c_void;
        #[link(name = "kernel32")]
        unsafe extern "system" {
            fn CreateFileW(
                name: *const u16,
                access: u32,
                share: u32,
                security: *const c_void,
                creation: u32,
                flags: u32,
                template: *mut c_void,
            ) -> *mut c_void;
            fn GetFinalPathNameByHandleW(
                handle: *mut c_void,
                name: *mut u16,
                size: u32,
                flags: u32,
            ) -> u32;
            fn CloseHandle(handle: *mut c_void) -> i32;
        }
        struct Handle(*mut c_void);
        impl Drop for Handle {
            fn drop(&mut self) {
                // This handle is created by this lookup and never shared.
                unsafe { CloseHandle(self.0) };
            }
        }
        let mut name = value.to_vec();
        name.push(0);
        // Match CPython's zero access/share and FILE_FLAG_BACKUP_SEMANTICS.
        let handle = unsafe {
            CreateFileW(
                name.as_ptr(),
                0,
                0,
                std::ptr::null(),
                3,
                0x02000000,
                std::ptr::null_mut(),
            )
        };
        if handle as isize == -1 {
            return Err(io::Error::last_os_error());
        }
        let handle = Handle(handle);
        let mut result = vec![0u16; 260];
        loop {
            let size = u32::try_from(result.len())
                .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "path is too long"))?;
            // The output buffer has size writable UTF-16 units; the handle is live.
            let length =
                unsafe { GetFinalPathNameByHandleW(handle.0, result.as_mut_ptr(), size, 0) };
            if length == 0 {
                return Err(io::Error::last_os_error());
            }
            if length < size {
                result.truncate(length as usize);
                return Ok(result);
            }
            result.resize(length as usize, 0);
        }
    }

    fn read_link(value: &[u16]) -> io::Result<Vec<u16>> {
        use std::ffi::c_void;
        use std::os::windows::{fs::OpenOptionsExt, io::AsRawHandle};
        #[link(name = "kernel32")]
        unsafe extern "system" {
            fn DeviceIoControl(
                handle: *mut c_void,
                code: u32,
                input: *const c_void,
                input_size: u32,
                output: *mut c_void,
                output_size: u32,
                returned: *mut u32,
                overlapped: *mut c_void,
            ) -> i32;
        }
        // Match CPython's access=0 and share=0 when opening the reparse point.
        let file = std::fs::OpenOptions::new()
            .access_mode(0)
            .share_mode(0)
            .custom_flags(0x00200000 | 0x02000000)
            .open(path(value))?;
        let mut bytes = vec![0u8; 16384];
        let mut returned = 0u32;
        // The file owns the handle; the initialized buffer is writable for its full size.
        let success = unsafe {
            DeviceIoControl(
                file.as_raw_handle(),
                0x000900a8,
                std::ptr::null(),
                0,
                bytes.as_mut_ptr().cast(),
                bytes.len() as u32,
                &mut returned,
                std::ptr::null_mut(),
            )
        };
        if success == 0 {
            return Err(io::Error::last_os_error());
        }
        drop(file);
        let bytes = bytes
            .get(..returned as usize)
            .ok_or_else(|| io::Error::from_raw_os_error(4392))?;
        crate::knowledge_path::windows_reparse::target(bytes)
    }

    fn readlink_deep(input: &[u16]) -> io::Result<Vec<u16>> {
        let mut value = input.to_vec();
        let mut seen = HashSet::new();
        while seen.insert(normcase(&value)?) {
            match read_link(&value) {
                Ok(target) => {
                    let (drive, root, _) = splitroot(&target);
                    if drive.is_empty() || root.is_empty() {
                        if !std::fs::symlink_metadata(path(&value))?
                            .file_type()
                            .is_symlink()
                        {
                            break;
                        }
                        value = normalize(&join(&split(&value).0, &target));
                    } else {
                        value = target;
                    }
                }
                Err(error)
                    if matches!(
                        error.raw_os_error(),
                        Some(1 | 2 | 3 | 5 | 21 | 32 | 50 | 67 | 87 | 4390 | 4392 | 4393)
                    ) =>
                {
                    break;
                }
                Err(error) => return Err(error),
            }
        }
        Ok(value)
    }

    fn nonstrict(mut value: Vec<u16>) -> io::Result<Vec<u16>> {
        let mut tail = Vec::new();
        while !value.is_empty() {
            match final_path(&value) {
                Ok(resolved) => {
                    return Ok(if tail.is_empty() {
                        resolved
                    } else {
                        join(&resolved, &tail)
                    });
                }
                Err(error) => {
                    let code = error.raw_os_error();
                    if !matches!(
                        code,
                        Some(
                            1 | 2
                                | 3
                                | 5
                                | 21
                                | 32
                                | 50
                                | 53
                                | 65
                                | 67
                                | 87
                                | 123
                                | 161
                                | 1005
                                | 1920
                                | 1921
                        )
                    ) {
                        return Err(error);
                    }
                    if let Ok(resolved) = readlink_deep(&value) {
                        if resolved != value {
                            return Ok(if tail.is_empty() {
                                resolved
                            } else {
                                join(&resolved, &tail)
                            });
                        }
                    }
                    let (head, mut name) = split(&value);
                    if matches!(code, Some(1 | 5 | 32 | 50 | 87 | 1920 | 1921)) {
                        if let Ok(real_name) = filename(&value) {
                            name = real_name;
                        }
                    }
                    value = head;
                    if !value.is_empty() && name.is_empty() {
                        value.extend(tail);
                        return Ok(value);
                    }
                    tail = if tail.is_empty() {
                        name
                    } else {
                        join(&name, &tail)
                    };
                }
            }
        }
        Ok(tail)
    }

    // Directory enumeration need not have the same access rights as opening a file.
    fn filename(value: &[u16]) -> io::Result<Vec<u16>> {
        use std::ffi::c_void;
        #[repr(C)]
        struct FindData {
            attributes: u32,
            creation: [u32; 2],
            access: [u32; 2],
            write: [u32; 2],
            size_high: u32,
            size_low: u32,
            reserved: [u32; 2],
            name: [u16; 260],
            alternate: [u16; 14],
        }
        #[link(name = "kernel32")]
        unsafe extern "system" {
            fn FindFirstFileW(name: *const u16, data: *mut FindData) -> *mut c_void;
            fn FindClose(handle: *mut c_void) -> i32;
        }
        let mut name = value.to_vec();
        name.push(0);
        let mut data = std::mem::MaybeUninit::<FindData>::uninit();
        // Both buffers live through the call; FindFirstFileW initializes data on success.
        let handle = unsafe { FindFirstFileW(name.as_ptr(), data.as_mut_ptr()) };
        if handle as isize == -1 {
            return Err(io::Error::last_os_error());
        }
        // A valid search handle belongs to this call and must be closed once.
        unsafe { FindClose(handle) };
        // Success guarantees a populated WIN32_FIND_DATAW.
        let data = unsafe { data.assume_init() };
        let end = data
            .name
            .iter()
            .position(|value| *value == 0)
            .unwrap_or(260);
        Ok(data.name[..end].to_vec())
    }

    pub(super) fn resolve(input: &Path) -> io::Result<PathBuf> {
        let mut value = normalize(&wide(input));
        let cwd = wide(&std::env::current_dir()?);
        if normcase(&value)? == [b'n' as u16, b'u' as u16, b'l' as u16] {
            return Ok(PathBuf::from(r"\\.\NUL"));
        }
        let had_prefix = value.starts_with(PREFIX);
        let (drive, root, _) = splitroot(&value);
        if !had_prefix && (drive.is_empty() || root.is_empty()) {
            value = join(&cwd, &value);
        }
        // The native API rejects NUL; CPython's non-strict branch returns it unchanged.
        if value.contains(&0) {
            return Ok(path(&normalize(&value)));
        }
        let initial_error;
        match final_path(&value) {
            Ok(resolved) => {
                value = resolved;
                initial_error = Some(0);
            }
            Err(error) => {
                initial_error = error.raw_os_error();
                value = nonstrict(value)?;
            }
        }
        if !had_prefix && value.starts_with(PREFIX) {
            let stripped = if value.starts_with(UNC_PREFIX) {
                [vec![SEP, SEP], value[8..].to_vec()].concat()
            } else {
                value[4..].to_vec()
            };
            match final_path(&stripped) {
                Ok(resolved) if resolved == value => value = stripped,
                Err(error) if error.raw_os_error() == initial_error => value = stripped,
                _ => {}
            }
        }
        Ok(path(&value))
    }
}

#[cfg(not(any(unix, windows)))]
mod platform {
    use super::*;

    pub(super) fn resolve(_path: &Path) -> io::Result<PathBuf> {
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "file path resolution requires Unix or Windows",
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::sync::atomic::{AtomicU64, Ordering};

    struct Fixture(PathBuf);

    impl Fixture {
        fn new() -> Self {
            static NEXT: AtomicU64 = AtomicU64::new(0);
            loop {
                let path = std::env::temp_dir().join(format!(
                    "loom-knowledge-path-{}-{}",
                    std::process::id(),
                    NEXT.fetch_add(1, Ordering::Relaxed)
                ));
                match fs::create_dir(&path) {
                    Ok(()) => {
                        let path = fs::canonicalize(path).unwrap();
                        #[cfg(windows)]
                        let path =
                            PathBuf::from(path.to_str().unwrap().strip_prefix(r"\\?\").unwrap());
                        return Self(path);
                    }
                    Err(error) if error.kind() == io::ErrorKind::AlreadyExists => continue,
                    Err(error) => panic!("create fixture: {error}"),
                }
            }
        }

        fn path(&self, name: &str) -> PathBuf {
            self.0.join(name)
        }

        fn assert_paths(&self, cases: &[(&str, &str)]) {
            for (input, expected) in cases {
                assert_eq!(
                    resolve(&self.path(input)).unwrap(),
                    self.path(expected),
                    "{input}"
                );
            }
        }
    }

    impl Drop for Fixture {
        fn drop(&mut self) {
            fs::remove_dir_all(&self.0).expect("remove this test's fixture");
        }
    }

    // Unix goldens are captured from CPython 3.14.7 Path.resolve(strict=False)
    // on macOS. Only the fixture root and CWD are substituted at test time.
    #[test]
    fn existing_removed_and_missing_paths_match_python() {
        let fixture = Fixture::new();
        fs::create_dir(fixture.path("dir")).unwrap();
        let file = fixture.path("dir/notes.tar.gz");
        fs::write(&file, b"content").unwrap();
        fixture.assert_paths(&[
            ("dir/notes.tar.gz", "dir/notes.tar.gz"),
            ("dir/../dir/notes.tar.gz", "dir/notes.tar.gz"),
            ("missing/../dir/notes.tar.gz", "dir/notes.tar.gz"),
            ("notes.tar.gz/child/..", "notes.tar.gz"),
        ]);
        for input in ["", ".", "missing/../."] {
            assert_eq!(
                resolve(Path::new(input)).unwrap(),
                std::env::current_dir().unwrap()
            );
        }
        let bytes = fs::read(&file).unwrap();
        fs::remove_file(&file).unwrap();
        assert_eq!(bytes, b"content");
        assert_eq!(resolve(&file).unwrap(), file);
    }

    #[test]
    fn special_filenames_are_not_url_encoded() {
        let fixture = Fixture::new();
        for name in ["space #%.md", "\u{4e2d}\u{6587}.tar.gz", ".hidden"] {
            let file = fixture.path(name);
            fs::write(&file, b"content").unwrap();
            assert_eq!(resolve(&file).unwrap(), file);
            assert_eq!(resolve(&file).unwrap().file_name(), file.file_name());
        }
    }

    #[cfg(unix)]
    fn symlink(target: impl AsRef<Path>, link: impl AsRef<Path>) {
        std::os::unix::fs::symlink(target, link).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn symlinks_parents_missing_suffixes_and_retargeting_match_python() {
        let fixture = Fixture::new();
        fs::create_dir_all(fixture.path("target/nested")).unwrap();
        fs::create_dir(fixture.path("other")).unwrap();
        fs::write(fixture.path("target/notes.md"), b"first").unwrap();
        fs::write(fixture.path("other/notes.md"), b"second").unwrap();
        symlink("target/nested", fixture.path("link"));
        symlink("target", fixture.path("alias"));
        symlink(fixture.path("target"), fixture.path("absolute"));
        symlink("missing", fixture.path("dangling"));
        fixture.assert_paths(&[
            ("link/../notes.md", "target/notes.md"),
            ("missing/../alias/notes.md", "target/notes.md"),
            ("absolute/notes.md", "target/notes.md"),
            ("dangling/../alias/notes.md", "target/notes.md"),
            ("alias/missing/../../alias/notes.md", "target/notes.md"),
            ("alias/../alias/notes.md", "target/notes.md"),
        ]);
        let bytes = fs::read(fixture.path("alias/notes.md")).unwrap();
        fs::remove_file(fixture.path("target/notes.md")).unwrap();
        fixture.assert_paths(&[("alias/notes.md", "target/notes.md")]);
        fs::remove_file(fixture.path("alias")).unwrap();
        symlink("other", fixture.path("alias"));
        assert_eq!(bytes, b"first");
        assert_eq!(
            resolve(&fixture.path("alias/notes.md")).unwrap(),
            fixture.path("other/notes.md")
        );
    }

    #[cfg(unix)]
    #[test]
    fn symlink_cycles_match_python_without_recursion() {
        let fixture = Fixture::new();
        symlink("self", fixture.path("self"));
        symlink("b", fixture.path("a"));
        symlink("a", fixture.path("b"));
        symlink("self/child", fixture.path("growing"));
        fs::create_dir(fixture.path("target")).unwrap();
        symlink("target", fixture.path("good"));
        fixture.assert_paths(&[
            ("self", "self"),
            ("self/file", "self/file"),
            ("a", "a"),
            ("b", "b"),
            ("a/../good/file", "target/file"),
            ("growing", "self/child"),
        ]);
        assert!(fs::read(fixture.path("self")).is_err());
    }

    #[cfg(unix)]
    #[test]
    fn long_symlink_chains_are_not_limited_by_canonicalize() {
        let fixture = Fixture::new();
        fs::write(fixture.path("target"), b"content").unwrap();
        for index in 0..300 {
            let target = if index == 299 {
                "target".to_string()
            } else {
                format!("link-{}", index + 1)
            };
            symlink(target, fixture.path(&format!("link-{index}")));
        }
        assert_eq!(
            resolve(&fixture.path("link-0")).unwrap(),
            fixture.path("target")
        );
    }

    #[cfg(unix)]
    #[test]
    fn non_directory_and_non_utf8_filesystem_paths_match_python() {
        use std::ffi::OsString;
        use std::os::unix::ffi::OsStringExt;
        let fixture = Fixture::new();
        fs::write(fixture.path("file"), b"content").unwrap();
        symlink("file", fixture.path("link"));
        let file = fixture.0.join(OsString::from_vec(b"raw-\xff".to_vec()));
        // macOS rejects invalid UTF-8 names even though PathBuf can represent them.
        #[cfg(not(target_os = "macos"))]
        fs::write(&file, b"content").unwrap();
        fixture.assert_paths(&[
            ("file/child", "file/child"),
            ("file/../link", "file"),
            ("link/child/..", "file"),
        ]);
        assert_eq!(resolve(&file).unwrap(), file);
        assert_eq!(resolve(Path::new("//")).unwrap(), Path::new("/"));
        assert_eq!(resolve(Path::new("///")).unwrap(), Path::new("/"));
    }

    #[cfg(unix)]
    #[test]
    fn permission_denied_after_read_matches_python() {
        use std::os::unix::fs::PermissionsExt;
        struct Restore(PathBuf);
        impl Drop for Restore {
            fn drop(&mut self) {
                fs::set_permissions(&self.0, fs::Permissions::from_mode(0o700)).unwrap();
            }
        }
        let fixture = Fixture::new();
        let directory = fixture.path("private");
        fs::create_dir(&directory).unwrap();
        fs::write(directory.join("notes.md"), b"content").unwrap();
        symlink("../target", directory.join("link"));
        fs::create_dir(fixture.path("target")).unwrap();
        let bytes = fs::read(directory.join("notes.md")).unwrap();
        let restore = Restore(directory.clone());
        fs::set_permissions(&directory, fs::Permissions::from_mode(0o0)).unwrap();
        assert_eq!(bytes, b"content");
        fixture.assert_paths(&[
            ("private/notes.md", "private/notes.md"),
            ("private/missing/../../target", "target"),
        ]);
        // Root may traverse mode 000; the injected test always exercises denial.
        let expected = if fs::symlink_metadata(directory.join("link")).is_err() {
            directory.join("link/file")
        } else {
            fixture.path("target/file")
        };
        assert_eq!(resolve(&directory.join("link/file")).unwrap(), expected);
        drop(restore);
    }

    #[cfg(windows)]
    #[test]
    fn windows_drive_root_and_prefix_paths() {
        let fixture = Fixture::new();
        fs::write(fixture.path("notes.md"), b"content").unwrap();
        let file = fixture.path("notes.md");
        let verbatim = fs::canonicalize(&file).unwrap();
        let text = file.to_str().unwrap();
        let root_relative = PathBuf::from(&text[2..]);
        let drive_relative = PathBuf::from(format!("{}notes.md", &text[..2]));
        // Windows expectations require native execution, not Unix oracle fixtures.
        assert_eq!(resolve(&file).unwrap(), file);
        assert_eq!(resolve(&verbatim).unwrap(), verbatim);
        // Root-relative paths use the cwd drive, which may differ from the temp drive.
        let root_absolute = std::path::absolute(&root_relative).unwrap();
        assert_eq!(
            resolve(&root_relative).unwrap(),
            resolve(&root_absolute).unwrap()
        );
        let absolute = std::path::absolute(&drive_relative).unwrap();
        assert_eq!(
            resolve(&drive_relative).unwrap(),
            resolve(&absolute).unwrap()
        );
        fixture.assert_paths(&[("missing/../notes.md", "notes.md")]);
        assert_eq!(resolve(Path::new("nul")).unwrap(), Path::new(r"\\.\NUL"));
    }

    #[cfg(windows)]
    #[test]
    fn windows_verbatim_names_and_long_paths() {
        let fixture = Fixture::new();
        let root = fs::canonicalize(&fixture.0).unwrap();
        let unusual = root.join("trailing. ");
        fs::write(&unusual, b"content").unwrap();
        let mut long = root.clone();
        for _ in 0..20 {
            long.push("long-directory");
        }
        fs::create_dir_all(&long).unwrap();
        let file = long.join("notes.md");
        fs::write(&file, b"content").unwrap();
        for input in [unusual, file, root.join("missing. ")] {
            assert_eq!(resolve(&input).unwrap(), input);
        }
    }

    #[cfg(windows)]
    #[test]
    fn windows_deleted_target_keeps_explicit_prefix_after_read() {
        let fixture = Fixture::new();
        let target = fixture.path("target.md");
        let link = fixture.path("link.md");
        fs::write(&target, b"content").unwrap();
        let explicit_target = fs::canonicalize(&target).unwrap();
        std::os::windows::fs::symlink_file(&explicit_target, &link).unwrap();
        let explicit_link = fs::canonicalize(&fixture.0).unwrap().join("link.md");
        assert_eq!(fs::read(&explicit_link).unwrap(), b"content");
        fs::remove_file(&target).unwrap();
        assert_eq!(resolve(&explicit_link).unwrap(), explicit_target);
    }
}
