//! The editor and its viewport use the same grapheme and cell boundaries.
use pyo3::prelude::*;
use unicode_segmentation::UnicodeSegmentation;
use unicode_width::UnicodeWidthStr;

#[pyclass(module = "vega_punk._terminal")]
#[derive(Default)]
pub struct Editor {
    #[pyo3(get)]
    pub(crate) text: String,
    cursor: usize,
    width: usize,
}

pub struct Rows<'a> {
    pub lines: Vec<&'a str>,
    pub row: usize,
    pub column: usize,
}

impl Editor {
    pub fn layout(&mut self, width: usize) -> Rows<'_> {
        self.width = width.max(1);
        let mut lines = Vec::new();
        let (mut start, mut x, mut row, mut column) = (0, 0, 0, 0);
        for (i, g) in self.text.grapheme_indices(true) {
            let w = g.width();
            if g != "\n" && x > 0 && x + w > self.width {
                lines.push(&self.text[start..i]);
                start = i;
                x = 0;
            }
            if i == self.cursor {
                (row, column) = (lines.len(), x);
            }
            if g == "\n" {
                lines.push(&self.text[start..i]);
                start = i + 1;
                x = 0;
            } else {
                x += w;
            }
        }
        if self.cursor == self.text.len() {
            (row, column) = (lines.len(), x);
        }
        lines.push(&self.text[start..]);
        Rows { lines, row, column }
    }

    fn vertical(&mut self, down: bool) {
        let base = self.text.as_ptr() as usize;
        let rows = self.layout(self.width);
        let dest = if down {
            rows.row + 1
        } else {
            rows.row.wrapping_sub(1)
        };
        if let Some(line) = rows.lines.get(dest) {
            let mut x = 0;
            let mut pos = line.as_ptr() as usize - base;
            for g in line.graphemes(true) {
                x += g.width();
                if x > rows.column {
                    break;
                }
                pos += g.len();
            }
            self.cursor = pos;
        }
    }
}

#[pymethods]
impl Editor {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    fn load_text(&mut self, text: &str) {
        self.text.clear();
        self.cursor = 0;
        self.edit("paste", text);
    }

    pub(crate) fn edit(&mut self, key: &str, data: &str) {
        let left = &self.text[..self.cursor];
        let right = &self.text[self.cursor..];
        let prev = || {
            left.grapheme_indices(true)
                .next_back()
                .map_or(0, |(i, _)| i)
        };
        let next = || self.cursor + right.graphemes(true).next().map_or(0, str::len);
        let home = || left.rfind('\n').map_or(0, |i| i + 1);
        let end = || self.cursor + right.find('\n').unwrap_or(right.len());
        let word = || {
            left.trim_end()
                .trim_end_matches(|c: char| !c.is_whitespace())
                .len()
        };
        match key {
            "text" | "paste" | "enter" => {
                let insert = if key == "enter" {
                    "\n".to_owned()
                } else {
                    data.replace("\r\n", "\n")
                        .replace('\r', "\n")
                        .replace('\t', "    ")
                        .chars()
                        .filter(|&c| !c.is_control() || c == '\n')
                        .collect()
                };
                self.text.insert_str(self.cursor, &insert);
                self.cursor += insert.len();
            }
            "left" | "ctrl+b" => self.cursor = prev(),
            "right" | "ctrl+f" => self.cursor = next(),
            "up" | "down" => self.vertical(key == "down"),
            "home" | "ctrl+a" => self.cursor = home(),
            "end" | "ctrl+e" => self.cursor = end(),
            "alt+b" | "ctrl+left" => self.cursor = word(),
            "alt+f" | "ctrl+right" => {
                self.cursor += right.len()
                    - right
                        .trim_start()
                        .trim_start_matches(|c: char| !c.is_whitespace())
                        .len()
            }
            "backspace" | "ctrl+h" | "ctrl+u" | "ctrl+w" | "alt+backspace" => {
                let start = match key {
                    "ctrl+u" => home(),
                    "ctrl+w" | "alt+backspace" => word(),
                    _ => prev(),
                };
                self.text.replace_range(start..self.cursor, "");
                self.cursor = start;
            }
            "delete" | "ctrl+d" | "ctrl+k" => {
                let stop = if key == "ctrl+k" { end() } else { next() };
                self.text.replace_range(self.cursor..stop, "");
            }
            _ => {}
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn multiline_paste_and_wide_characters() {
        let mut e = Editor::new();
        e.load_text("ab界\r\n👩‍💻\x1b");
        e.edit("backspace", "");
        assert_eq!(e.layout(3).lines, ["ab", "界", ""]);
        e.edit("up", "");
        e.edit("text", "c");
        assert_eq!(e.text, "abc界\n");
    }
}
