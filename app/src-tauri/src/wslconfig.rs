//! WSL 2's limits for every distro (memory, processors, swap) as `%USERPROFILE%\.wslconfig` sets
//! them. Read only: they apply to Docker Desktop's, Rancher Desktop's and every other distro too,
//! and take effect only after `wsl --shutdown`, so Pierside shows them and never writes the file.

use serde::Serialize;
use std::path::PathBuf;

/// What `[wsl2]` sets; None: WSL's default (memory: half of the computer's, processors: all,
/// swap: a quarter of the memory).
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Limits {
    /// The file's own words, e.g. "8GB".
    pub memory: Option<String>,
    pub memory_bytes: Option<u64>,
    pub processors: Option<u32>,
    pub swap: Option<String>,
    pub swap_bytes: Option<u64>,
}

pub fn path() -> Option<PathBuf> {
    std::env::var_os("USERPROFILE").map(|h| PathBuf::from(h).join(".wslconfig"))
}

/// The file's limits (None: there is no file).
pub fn read() -> Option<Limits> {
    let text = std::fs::read(path()?).ok()?;
    // Notepad may save it as UTF-8 with a BOM; WSL itself reads UTF-8.
    let text = String::from_utf8_lossy(&text);
    Some(parse(text.trim_start_matches('\u{feff}')))
}

pub fn parse(text: &str) -> Limits {
    let mut l = Limits::default();
    let mut in_wsl2 = false;
    for line in text.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') || line.starts_with(';') {
            continue;
        }
        if let Some(section) = line.strip_prefix('[').and_then(|s| s.strip_suffix(']')) {
            in_wsl2 = section.trim().eq_ignore_ascii_case("wsl2");
            continue;
        }
        if !in_wsl2 {
            continue;
        }
        let Some((key, value)) = line.split_once('=') else { continue };
        // A comment after the value (WSL takes `memory=8GB # half`).
        let value = value.split(['#', ';']).next().unwrap_or("").trim().trim_matches('"').trim();
        if value.is_empty() {
            continue;
        }
        match key.trim().to_ascii_lowercase().as_str() {
            "memory" => {
                l.memory = Some(value.to_string());
                l.memory_bytes = size(value);
            }
            "processors" => l.processors = value.parse().ok(),
            "swap" => {
                l.swap = Some(value.to_string());
                l.swap_bytes = size(value);
            }
            _ => {}
        }
    }
    l
}

/// "8GB", "512MB", "2 GB", "1024" (bytes) → bytes; WSL counts in 1024s.
pub fn size(s: &str) -> Option<u64> {
    let s = s.trim().to_ascii_uppercase();
    let split = s.find(|c: char| !(c.is_ascii_digit() || c == '.')).unwrap_or(s.len());
    let (num, unit) = s.split_at(split);
    let n: f64 = num.parse().ok()?;
    let mult: u64 = match unit.trim() {
        "" | "B" => 1,
        "K" | "KB" => 1 << 10,
        "M" | "MB" => 1 << 20,
        "G" | "GB" => 1 << 30,
        "T" | "TB" => 1 << 40,
        _ => return None,
    };
    Some((n * mult as f64) as u64)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_the_wsl2_section() {
        let l = parse(
            "# my settings\n[experimental]\nmemory=1GB\n\n[wsl2]\r\nmemory = 8GB # half\r\nprocessors=4\r\nswap=0\r\nlocalhostForwarding=true\r\n[other]\nprocessors=2\n",
        );
        assert_eq!(l.memory.as_deref(), Some("8GB"));
        assert_eq!(l.memory_bytes, Some(8 << 30));
        assert_eq!(l.processors, Some(4));
        assert_eq!(l.swap.as_deref(), Some("0"));
        assert_eq!(l.swap_bytes, Some(0));
        assert_eq!(parse("[WSL2]\nMemory=\"512MB\"\n").memory_bytes, Some(512 << 20));
        assert_eq!(parse("memory=8GB\n"), Limits::default(), "outside [wsl2]");
        assert_eq!(parse("[wsl2]\nprocessors=many\n").processors, None);
    }

    #[test]
    fn reads_sizes() {
        assert_eq!(size("2 GB"), Some(2 << 30));
        assert_eq!(size("1.5GB"), Some(3 << 29));
        assert_eq!(size("1024"), Some(1024));
        assert_eq!(size("4g"), Some(4 << 30));
        assert_eq!(size("lots"), None);
        assert_eq!(size("8XB"), None);
    }
}
