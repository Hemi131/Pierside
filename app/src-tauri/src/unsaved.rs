//! What closing the app would lose: edits that aren't saved and uploads that are running, as the page
//! reports them (ui/src/api/unsaved.ts). The app asks in a dialog of its own, so that it works while the
//! page hangs too. The names come from containers, volumes and servers, so they are only shown, cleaned.

const NAMES: usize = 5;
const NAME_LEN: usize = 70;

#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct Unsaved {
    edits: Names,
    uploads: Names,
}

/// The first few names, cleaned, and how many there are.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
struct Names {
    shown: Vec<String>,
    count: usize,
}

impl Names {
    fn new(all: &[String]) -> Self {
        Names { shown: all.iter().take(NAMES).map(|n| clean(n)).collect(), count: all.len() }
    }

    fn list(&self) -> String {
        let more = self.count - self.shown.len();
        let names = self.shown.join("\n    ");
        if more > 0 {
            format!("    {names}\n    and {more} more")
        } else {
            format!("    {names}")
        }
    }
}

/// One line, without characters that hide or reorder text; a long path keeps its end, which names the file.
fn clean(name: &str) -> String {
    let hidden = |c: char| {
        c.is_control() || matches!(c, '\u{ad}' | '\u{61c}' | '\u{200b}'..='\u{200f}' | '\u{2028}'..='\u{202e}' | '\u{2060}'..='\u{206f}' | '\u{feff}')
    };
    let shown: Vec<char> = name.chars().map(|c| if hidden(c) { '\u{fffd}' } else { c }).collect();
    if shown.len() <= NAME_LEN {
        return shown.into_iter().collect();
    }
    std::iter::once('…').chain(shown[shown.len() - NAME_LEN + 1..].iter().copied()).collect()
}

impl Unsaved {
    pub fn new(edits: &[String], uploads: &[String]) -> Self {
        Unsaved { edits: Names::new(edits), uploads: Names::new(uploads) }
    }

    /// What quitting loses, in words; None: nothing.
    pub fn losing(&self) -> Option<String> {
        let mut parts = Vec::new();
        if self.edits.count > 0 {
            parts.push(format!("Changes that haven't been saved:\n{}", self.edits.list()));
        }
        if self.uploads.count > 0 {
            parts.push(format!("Uploads that aren't finished:\n{}", self.uploads.list()));
        }
        (!parts.is_empty()).then(|| parts.join("\n\n"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(names: &[&str]) -> Vec<String> {
        names.iter().map(|n| n.to_string()).collect()
    }

    #[test]
    fn says_what_is_lost() {
        assert_eq!(Unsaved::default().losing(), None);
        assert_eq!(Unsaved::new(&[], &[]).losing(), None);
        let t = Unsaved::new(&s(&["/etc/a.conf"]), &[]).losing().unwrap();
        assert!(t.contains("/etc/a.conf") && !t.contains("Uploads"), "{t}");
        let t = Unsaved::new(&[], &s(&["big.iso"])).losing().unwrap();
        assert!(t.contains("big.iso") && !t.contains("Changes"), "{t}");
        let many: Vec<String> = (0..8).map(|i| format!("f{i}")).collect();
        let t = Unsaved::new(&many, &s(&["big.iso"])).losing().unwrap();
        assert!(t.contains("f4\n    and 3 more") && !t.contains("f5") && t.contains("big.iso"), "{t}");
    }

    #[test]
    fn a_name_cant_write_the_dialog() {
        let t = clean("a\n\nNothing is lost.\u{202e}fnoc\u{200b}\u{9b}");
        assert!(!t.chars().any(|c| c.is_control() || c == '\u{202e}' || c == '\u{200b}'), "{t:?}");
        let long = clean(&format!("/{}/end.conf", "ž".repeat(5000)));
        assert_eq!(long.chars().count(), NAME_LEN);
        assert!(long.starts_with('…') && long.ends_with("/end.conf"));
    }
}
