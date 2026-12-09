//! The fonts installed on this system, for the name badge's font menu.

use std::process::{Command, Stdio};
use std::sync::mpsc::{self, Receiver};

#[derive(Default)]
pub struct FontList {
    pub families: Vec<String>,
    pending: Option<Receiver<Vec<String>>>,
    asked: bool,
    /// Text typed into the menu's search box.
    pub filter: String,
}

/// Turn `fc-list` output (one family per line, possibly with duplicates and
/// comma-separated aliases) into a sorted list of unique names.
pub fn parse_families(output: &str) -> Vec<String> {
    let mut families: Vec<String> = output
        .lines()
        .filter_map(|line| line.split(',').next())
        .map(str::trim)
        .filter(|name| !name.is_empty() && !name.starts_with('.'))
        .map(str::to_owned)
        .collect();
    families.sort_by_key(|name| name.to_lowercase());
    families.dedup();
    families
}

/// Turn `reg query` output for the installed-fonts key into family names.
/// A value is named like `Segoe UI Bold Italic (TrueType)`, and one file may
/// hold several faces: `Cambria & Cambria Math (TrueType)`.
pub fn parse_registry_fonts(output: &str) -> Vec<String> {
    const STYLES: [&str; 14] = [
        "Bold",
        "Italic",
        "Oblique",
        "Regular",
        "Light",
        "Semibold",
        "Semilight",
        "Black",
        "Medium",
        "Thin",
        "Condensed",
        "Demibold",
        "Heavy",
        "Narrow",
    ];
    let mut families: Vec<String> = output
        .lines()
        .filter_map(|line| line.split_once("REG_SZ"))
        .map(|(name, _)| name.trim())
        .map(|name| name.rsplit_once(" (").map_or(name, |(name, _)| name))
        .flat_map(|name| name.split(" & "))
        .map(|name| {
            let mut words: Vec<&str> = name.split_whitespace().collect();
            while words.len() > 1 && words.last().is_some_and(|word| STYLES.contains(word)) {
                words.pop();
            }
            words.join(" ")
        })
        .filter(|name| !name.is_empty())
        .collect();
    families.sort_by_key(|name| name.to_lowercase());
    families.dedup();
    families
}

/// The font families installed on this system.
fn installed_families() -> Vec<String> {
    if cfg!(windows) {
        return crate::conf::quiet_command("reg")
            .args([
                "query",
                r"HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts",
            ])
            .stdin(Stdio::null())
            .stderr(Stdio::null())
            .output()
            .map(|output| parse_registry_fonts(&String::from_utf8_lossy(&output.stdout)))
            .unwrap_or_default();
    }
    Command::new("fc-list")
        .args(["--format", "%{family}\n"])
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output()
        .map(|output| parse_families(&String::from_utf8_lossy(&output.stdout)))
        .unwrap_or_default()
}

impl FontList {
    /// A list that is already loaded, so tests never run `fc-list`.
    #[cfg(test)]
    pub fn with_families(families: &[&str]) -> Self {
        Self {
            families: families.iter().map(|name| (*name).to_owned()).collect(),
            asked: true,
            ..Self::default()
        }
    }

    /// Start listing fonts in the background the first time this is called,
    /// and pick up the result when it is ready.
    pub fn refresh(&mut self) {
        if !self.asked {
            self.asked = true;
            let (tx, rx) = mpsc::channel();
            self.pending = Some(rx);
            std::thread::spawn(move || {
                let _ = tx.send(installed_families());
            });
        }
        if let Some(rx) = &self.pending {
            if let Ok(families) = rx.try_recv() {
                self.families = families;
                self.pending = None;
            }
        }
    }

    pub fn loading(&self) -> bool {
        self.pending.is_some()
    }

    /// Families matching the search box, best matches (prefix) first.
    pub fn matches(&self) -> Vec<&str> {
        let wanted = self.filter.trim().to_lowercase();
        let mut found: Vec<&str> = self
            .families
            .iter()
            .map(String::as_str)
            .filter(|name| wanted.is_empty() || name.to_lowercase().contains(&wanted))
            .collect();
        found.sort_by_key(|name| !name.to_lowercase().starts_with(&wanted));
        found
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn families_are_unique_sorted_and_use_the_first_alias() {
        let listed = parse_families(
            "Noto Sans\nDejaVu Serif,DejaVu Serif Condensed\nnoto Mono\nNoto Sans\n\n.Hidden\n",
        );
        assert_eq!(listed, ["DejaVu Serif", "noto Mono", "Noto Sans"]);
    }

    #[test]
    fn search_puts_prefix_matches_first() {
        let fonts = FontList {
            families: vec!["Liberation Mono".into(), "Mono Sans".into(), "Serif".into()],
            filter: "mono".into(),
            ..FontList::default()
        };
        assert_eq!(fonts.matches(), ["Mono Sans", "Liberation Mono"]);
    }
}
